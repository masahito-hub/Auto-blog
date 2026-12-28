"""Update an existing WordPress draft in place from a newer reviewed version.

Why: the pipeline refuses a post whose slug already exists (publisher.create_post),
so a revised article could only be re-posted by trashing the draft first. This
step keeps the same post ID, the draft status and the already uploaded images.

When it acts (all must hold):
  - an open PR in SOURCE_REPO carries LABEL_UPDATE (default "ready-to-update")
  - the latest REVIEW verdict is a PASS for the PR's current head
  - the ledger already holds a handed-off version of that article (same slug)
    whose draft_postcheck recorded a post ID
  - the images in the new head are byte-identical to the handed-off version
    (changed or added images need a new upload: refused here)
  - WordPress still has that post as a draft (published posts are not touched)

What it sends: title, content (converted by the pipeline's own app.processor,
image paths replaced by the media URLs already in the draft, matched by order),
excerpt and status=draft. featured_media, categories and slug are left as they are.

Afterwards it re-reads the post and applies the same checks as draft_postcheck.
Dry run by default; --apply only through scripts/run_handoff.sh (shared lock).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.draft_postcheck import evaluate  # noqa: E402
from scripts.pr_to_inbox import (  # noqa: E402
    CONTENT_PREFIX,
    SOURCE_REPO,
    GitHub,
    HandoffError,
    Ledger,
    article_dirs,
    fetch_article,
    latest_verdict,
    normalize_and_validate,
    require_lock,
    reviewed_sha,
)

LABEL_UPDATE = os.environ.get("P2I_LABEL_UPDATE", "ready-to-update")
LABEL_DONE = os.environ.get("P2I_LABEL_DONE", "drafted")
IMG_SRC_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)
MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((images/[^)\s]+)\)")
# Only images uploaded to this WordPress are article images. Affiliate cards
# (product thumbnails, 1x1 tracking pixels) also use <img>, from other hosts.
UPLOADS_PATH = "/wp-content/uploads/"


class UpdateError(Exception):
    """The draft cannot be updated in place."""


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def previous_entry(ledger: Ledger, slug: str) -> tuple[str, dict] | None:
    """Most recent ledger entry for this slug that has a post ID."""
    found = None
    for key, e in ledger.data.items():
        if e.get("slug") == slug and (e.get("postcheck") or {}).get("post_id"):
            found = (key, e)
    return found


class WordPress:
    def __init__(self, base_url: str, user: str, password: str):
        self.base = base_url.rstrip("/")
        self.auth = (user, password)

    def get(self, post_id: int) -> dict:
        r = requests.get(f"{self.base}/wp-json/wp/v2/posts/{post_id}",
                         params={"context": "edit"}, auth=self.auth, timeout=30)
        r.raise_for_status()
        return r.json()

    def update(self, post_id: int, payload: dict) -> dict:
        r = requests.post(f"{self.base}/wp-json/wp/v2/posts/{post_id}",
                          json=payload, auth=self.auth, timeout=60)
        r.raise_for_status()
        return r.json()


def build_payload(art_files: dict[str, bytes], current_raw: str) -> tuple[dict, int]:
    """Convert with the pipeline's processor and reuse the draft's media URLs."""
    from app import processor  # the pipeline's own converter

    with tempfile.TemporaryDirectory() as d:
        wd = Path(d)
        for name, data in art_files.items():
            (wd / name).parent.mkdir(parents=True, exist_ok=True)
            (wd / name).write_bytes(data)
        pd = processor.parse_post_md(wd)
        refs = []
        for _alt, rel in MD_IMG_RE.findall(pd.content):
            if rel not in refs:
                refs.append(rel)
        urls = []
        for u in IMG_SRC_RE.findall(current_raw):
            if UPLOADS_PATH not in u:
                continue  # affiliate card image or pixel: kept as written in post.md
            if u not in urls:
                urls.append(u)
        if len(refs) != len(urls):
            raise UpdateError(f"本文の画像数が下書きと合わない（原稿 {len(refs)} / 下書き {len(urls)}）")
        content = pd.content
        for rel, url in zip(refs, urls, strict=True):
            content = content.replace(f"]({rel})", f"]({url})")
        pd.content = content
        payload = {
            "title": pd.title,
            "content": pd.get_html_content(),
            "excerpt": pd.description,
            "status": "draft",
        }
    return payload, len(refs)


FIELDS = ("title", "content", "excerpt")  # exactly what draft_update overwrites


def _raw(post: dict, field: str) -> str | None:
    """The stored (edit-context) text of a field, or None when it is missing."""
    v = post.get(field)
    if isinstance(v, dict):
        v = v.get("raw")
    return v.strip() if isinstance(v, str) else None


def fields_known(cur: dict) -> bool:
    return all(_raw(cur, f) is not None for f in FIELDS)


def same_fields(cur: dict, payload: dict) -> bool:
    """Every field we would overwrite equals ``payload`` (missing => not equal)."""
    return all(_raw(cur, f) is not None and _raw(cur, f) == (payload.get(f) or "").strip()
               for f in FIELDS)


def already_applied(cur: dict, payload: dict) -> bool:
    """The draft already holds exactly what we are about to send."""
    return same_fields(cur, payload)


def base_unchanged(cur: dict, prev_e: dict, old_payload: dict | None) -> bool:
    """Nothing touched the draft since our last recorded handoff.

    Either WordPress' ``modified`` still equals the value we recorded, or the
    draft still holds the previous version in every field we would overwrite
    (title, content, excerpt). When neither can be shown we do not overwrite
    (fail closed). GET and POST are not atomic, so this narrows the window but
    cannot rule out an edit made between them.
    """
    recorded = (prev_e.get("postcheck") or {}).get("modified")
    if recorded and cur.get("modified") == recorded:
        return True
    return old_payload is not None and same_fields(cur, old_payload)


def backup(ledger: Ledger, post_id: int, post: dict) -> Path:
    """Keep the draft as it was before the update (restore by sending it back,
    or from WordPress' own revisions)."""
    d = ledger.path.parent / "draft_update_backup"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{post_id}-{time.strftime('%Y%m%dT%H%M%S')}.json"
    keep = {k: post.get(k) for k in ("id", "status", "title", "content", "excerpt",
                                     "featured_media", "categories", "modified")}
    f.write_text(json.dumps(keep, ensure_ascii=False, indent=2))
    return f


def run(gh: GitHub, wp: WordPress | None, ledger: Ledger, apply: bool, out=print) -> list[str]:
    lines = []
    for pr in gh.ready_prs(LABEL_UPDATE):
        num, head = pr["number"], pr["head"]["sha"].lower()
        comments = gh.comments(num)
        rsha = reviewed_sha(comments)
        if not rsha or not head.startswith(rsha):
            last = latest_verdict(comments)
            seen = f"{last[0]} {last[1][:7]}" if last else "なし"
            lines.append(f"PR #{num}: SKIP 現在の版 {head[:7]} に有効なPASSがない（最新の判定: {seen}）")
            continue
        results = []
        for d in article_dirs(gh.changed_files(num), CONTENT_PREFIX):
            try:
                art = fetch_article(gh, d, head)
                manifest = normalize_and_validate(art)
                prev = previous_entry(ledger, manifest["slug"])
                if not prev:
                    raise UpdateError("投入済みの版が台帳にない（新規の投入は ready-to-draft で行う）")
                prev_key, prev_e = prev
                if prev_e.get("sha") == head:
                    pv = (prev_e.get("postcheck") or {}).get("verdict", "")
                    if not pv.startswith("PASS"):
                        raise UpdateError(f"同じ版（{head[:7]}）の前回の事後確認が {pv or '未記録'}（完了扱いにしない。現物を確認して担当判断）")
                    results.append(f"- {d}: 既に同じ版（{head[:7]}）")
                    continue
                post_id = prev_e["postcheck"]["post_id"]
                old = fetch_article(gh, d, prev_e["sha"])
                new_imgs = {k: sha(v) for k, v in art.files.items() if k.startswith("images/")}
                old_imgs = {k: sha(v) for k, v in old.files.items() if k.startswith("images/")}
                if new_imgs != old_imgs:
                    raise UpdateError("画像が前の版と違う（差し替え・追加は再アップロードが必要で、この経路の対象外）")
                if wp is None:
                    results.append(f"- {d}: UPDATE候補 下書きID {post_id}（{prev_e['sha'][:7]} → {head[:7]}）")
                    continue
                cur = wp.get(post_id)
                if cur.get("status") != "draft":
                    raise UpdateError(f"下書きID {post_id} は status={cur.get('status')}（下書き以外は更新しない）")
                raw = (cur.get("content") or {}).get("raw", "")
                payload, n_inline = build_payload(art.files, raw)
                key = f"{Path(d).name}-{head[:7]}.update"
                if not fields_known(cur):
                    raise UpdateError(f"下書きID {post_id} の題名・本文・抜粋の原文を取得できない（状態不明のため更新しない）")
                if already_applied(cur, payload):
                    # e.g. the previous run timed out after WordPress had saved it
                    problems = evaluate(cur, n_inline)
                    verdict = "PASS" if not problems else "FAIL " + "／".join(problems)
                    if not apply:
                        results.append(f"- {d}: 反映済み 下書きID {post_id}（{head[:7]}、--apply で記録のみ・再送なし）→ 現物 {verdict}")
                        continue
                    ledger.add(key, {**manifest, "updated_from": prev_key, "recovered": True,
                                     "postcheck": {"post_id": post_id, "verdict": verdict,
                                                   "modified": cur.get("modified")}}, num)
                    results.append(f"- {d}: UPDATED 反映済みを記録（再送なし）下書きID {post_id}（{prev_e['sha'][:7]} → {head[:7]}）→ 事後確認 {verdict}")
                    continue
                try:
                    old_payload, _ = build_payload(old.files, raw)
                except UpdateError:
                    old_payload = None
                if not base_unchanged(cur, prev_e, old_payload):
                    raise UpdateError(
                        f"下書きID {post_id} は前回の投入（{prev_e['sha'][:7]}）の後に変更されているか、"
                        f"前提を確かめられない（modified={cur.get('modified')}）。上書きしない：現物を照合して担当判断")
                if not apply:
                    results.append(f"- {d}: UPDATE予定 下書きID {post_id}（{prev_e['sha'][:7]} → {head[:7]}、画像は既存を再利用 {n_inline}点）")
                    continue
                saved = backup(ledger, post_id, cur)
                wp.update(post_id, payload)
                after = wp.get(post_id)
                problems = evaluate(after, n_inline)
                verdict = "PASS" if not problems else "FAIL " + "／".join(problems)
                ledger.add(key, {**manifest, "updated_from": prev_key,
                                 "postcheck": {"post_id": post_id, "verdict": verdict,
                                               "modified": after.get("modified")}}, num)
                results.append(f"- {d}: UPDATED 下書きID {post_id}（{prev_e['sha'][:7]} → {head[:7]}）→ 事後確認 {verdict}（更新前の控え: {saved.name}）")
            except (HandoffError, UpdateError, KeyError, requests.RequestException) as e:
                results.append(f"- {d}: FAIL {e}")
        body = f"draft_update（版 {head[:7]}）\n" + ("\n".join(results) or "- 対象の記事フォルダなし")
        lines.append(f"PR #{num}:\n{body}")
        if apply:
            gh.comment(num, body)
            if results and all(("UPDATED" in r and "PASS" in r) or "既に同じ版" in r for r in results):
                gh.swap_label(num, LABEL_UPDATE, LABEL_DONE)
    for ln in lines:
        out(ln)
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ledger", default=os.environ.get("P2I_LEDGER", "var/pr_to_inbox.json"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if args.apply:
        require_lock()
    from app.config import settings  # loads the pipeline's existing .env

    wp = WordPress(settings.wp_base_url, settings.wp_user, settings.wp_app_password)
    run(GitHub(SOURCE_REPO), wp, Ledger(Path(args.ledger)), args.apply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
