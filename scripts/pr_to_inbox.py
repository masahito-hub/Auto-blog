"""Hand reviewed article PRs from productivity-hub to the blog-pipeline inbox.

Flow (one pass, meant for cron):
  1. List open PRs in SOURCE_REPO that carry LABEL_READY.
  2. For each PR, require a reviewer comment ``REVIEW: PASS <sha>`` whose sha
     matches the PR head. A PASS for an older version is never reused.
  3. For each article folder ``<CONTENT_PREFIX>/<slug>/`` changed in the PR,
     download post.md and images/ at the head sha and build
     ``<slug>-<sha7>.zip``. The ZIP is validated before it is written:
     title/slug present, featured_image present and inside the ZIP,
     every inline image referenced in post.md present.
  4. Write the ZIP atomically into the inbox (the watcher waits for a stable
     file). Already handed-off (slug, sha) pairs are skipped, so a re-run or a
     failed label update never queues the same version twice.
  5. Comment the result on the PR and swap the label to LABEL_DONE.

The pipeline itself already forces ``status: draft`` on every post
(publisher.create_post). This script also rewrites status to draft so the
ZIP on disk says the same thing.

Default is a dry run. Pass ``--apply`` to write ZIPs, comments and labels.
Credentials: uses the ``gh`` CLI that is already authenticated on the host.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SOURCE_REPO = os.environ.get("P2I_SOURCE_REPO", "masahito-hub/productivity-hub")
CONTENT_PREFIX = os.environ.get("P2I_CONTENT_PREFIX", "content/pilot")
LABEL_READY = os.environ.get("P2I_LABEL_READY", "ready-to-draft")
LABEL_DONE = os.environ.get("P2I_LABEL_DONE", "drafted")
MAX_PER_RUN = int(os.environ.get("P2I_MAX_PER_RUN", "5"))
# Ceiling across all runs (counted in the ledger). The first rollout is capped
# at 5 drafts; raising it is an explicit Owner decision (change the env value).
MAX_TOTAL = int(os.environ.get("P2I_MAX_TOTAL", "5"))

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VERDICT_RE = re.compile(
    r"^\s*REVIEW:\s*(PASS|REVISE|BLOCKED)\s+([0-9a-f]{7,40})\b", re.IGNORECASE | re.MULTILINE
)
MIN_IMAGE_BYTES = 1024
INLINE_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")


LOCK_ENV = "P2I_LOCK_HELD"


def require_lock() -> None:
    """Refuse --apply unless started by scripts/run_handoff.sh.

    The wrapper holds one flock over both steps (pr_to_inbox, draft_postcheck)
    so cron and manual runs never update the ledger at the same time.
    """
    if os.environ.get(LOCK_ENV) != "1":
        raise SystemExit(
            "--apply must run through scripts/run_handoff.sh (shared lock + log); "
            "dry runs can be started directly"
        )


class HandoffError(Exception):
    """Article cannot be handed off as it is."""


@dataclass
class Article:
    slug_dir: str
    sha: str
    files: dict[str, bytes] = field(default_factory=dict)  # path inside zip -> bytes

    @property
    def zip_name(self) -> str:
        return f"{Path(self.slug_dir).name}-{self.sha[:7]}.zip"


# ---------------------------------------------------------------- gh helpers
def gh_json(args: list[str]):
    out = subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None


class GitHub:
    """Thin REST wrapper. Tests replace it with a fake."""

    def __init__(self, repo: str):
        self.repo = repo

    def ready_prs(self, label: str) -> list[dict]:
        prs = gh_json(["api", f"repos/{self.repo}/pulls?state=open&per_page=50"]) or []
        return [p for p in prs if any(lb["name"] == label for lb in p.get("labels", []))]

    def comments(self, number: int) -> list[str]:
        items = gh_json(["api", f"repos/{self.repo}/issues/{number}/comments?per_page=100"]) or []
        return [c.get("body", "") for c in items]

    def changed_files(self, number: int) -> list[str]:
        items = gh_json(["api", f"repos/{self.repo}/pulls/{number}/files?per_page=100"]) or []
        return [f["filename"] for f in items if f.get("status") != "removed"]

    def list_dir(self, path: str, ref: str) -> list[dict]:
        try:
            return gh_json(["api", f"repos/{self.repo}/contents/{path}?ref={ref}"]) or []
        except subprocess.CalledProcessError:
            return []

    def file_bytes(self, path: str, ref: str) -> bytes:
        item = gh_json(["api", f"repos/{self.repo}/contents/{path}?ref={ref}"])
        data = base64.b64decode(item.get("content") or "")
        if len(data) != item.get("size", len(data)):
            # Contents API leaves content empty above 1 MB; the blob API does not.
            blob = gh_json(["api", f"repos/{self.repo}/git/blobs/{item['sha']}"])
            data = base64.b64decode(blob["content"])
        if len(data) != item.get("size", len(data)):
            raise HandoffError(f"size mismatch for {path}: {len(data)} != {item.get('size')}")
        return data

    def comment(self, number: int, body: str) -> None:
        gh_json(["api", f"repos/{self.repo}/issues/{number}/comments", "-f", f"body={body}"])

    def swap_label(self, number: int, remove: str, add: str) -> None:
        gh_json(["api", f"repos/{self.repo}/issues/{number}/labels", "-f", f"labels[]={add}"])
        try:
            gh_json(["api", "-X", "DELETE", f"repos/{self.repo}/issues/{number}/labels/{remove}"])
        except subprocess.CalledProcessError:
            pass


# ---------------------------------------------------------------- core logic
def latest_verdict(comments: list[str]) -> tuple[str, str] | None:
    """Return (verdict, sha) of the most recent REVIEW line across all comments."""
    found = None
    for body in comments:
        for m in VERDICT_RE.finditer(body):
            found = (m.group(1).upper(), m.group(2).lower())
    return found


def reviewed_sha(comments: list[str]) -> str | None:
    """Sha of a PASS that is still the latest verdict. A later REVISE/BLOCKED,
    for any version, withdraws it."""
    v = latest_verdict(comments)
    return v[1] if v and v[0] == "PASS" else None


def article_dirs(files: list[str], prefix: str) -> list[str]:
    """Article folders touched by the PR, at any depth under ``prefix``.

    A folder is an article when the PR changes its ``post.md`` or a file in its
    ``images/``. Week folders such as ``work/2026-12-first-week/`` (README,
    manifest) are therefore never mistaken for an article, and the prefix does
    not have to be changed every week.
    """
    dirs = []
    pre = prefix.rstrip("/") + "/"
    for f in files:
        if not f.startswith(pre):
            continue
        if f.endswith("/post.md"):
            d = f[: -len("/post.md")]
        elif "/images/" in f:
            d = f.split("/images/", 1)[0]
        else:
            continue
        if d + "/" != pre and d not in dirs:
            dirs.append(d)
    return dirs


def fetch_article(gh: GitHub, slug_dir: str, sha: str) -> Article:
    art = Article(slug_dir=slug_dir, sha=sha)
    art.files["post.md"] = gh.file_bytes(f"{slug_dir}/post.md", sha)
    for item in gh.list_dir(f"{slug_dir}/images", sha):
        if item.get("type") == "file" and Path(item["name"]).suffix.lower() in IMAGE_EXT:
            art.files[f"images/{item['name']}"] = gh.file_bytes(item["path"], sha)
    return art


EXT_FORMATS = {
    ".png": {"PNG"},
    ".jpg": {"JPEG", "MPO"},
    ".jpeg": {"JPEG", "MPO"},
    ".gif": {"GIF"},
    ".webp": {"WEBP"},
}


def check_image(name: str, data: bytes) -> None:
    """Reject empty, tiny, undecodable or mislabelled images.

    Pillow is required: without it we cannot prove the bytes decode, so the
    check fails closed instead of falling back to a signature check.
    """
    if len(data) < MIN_IMAGE_BYTES:
        raise HandoffError(f"image too small or empty: {name} ({len(data)} bytes)")
    try:
        from PIL import Image
    except ImportError:
        raise HandoffError(
            "Pillow is required to verify images (pip install -r requirements.txt)"
        ) from None
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            im.verify()  # structure / CRC
        with Image.open(io.BytesIO(data)) as im:
            im.load()  # full pixel decode: catches truncated data
    except Exception as e:  # PIL raises several types for broken files
        raise HandoffError(f"image cannot be decoded: {name} ({type(e).__name__})") from None
    allowed = EXT_FORMATS.get(Path(name).suffix.lower())
    if allowed is not None and fmt not in allowed:
        raise HandoffError(f"image format {fmt} does not match extension: {name}")


def normalize_and_validate(art: Article) -> dict:
    """Validate the article and force status: draft. Returns a manifest."""
    text = art.files["post.md"].decode("utf-8")
    if not text.startswith("---"):
        raise HandoffError("post.md must start with YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise HandoffError("frontmatter is not closed")
    fm = yaml.safe_load(parts[1]) or {}
    body = parts[2]
    for key in ("title", "slug"):
        if not fm.get(key):
            raise HandoffError(f"missing frontmatter: {key}")
    featured = fm.get("featured_image")
    if not featured:
        raise HandoffError("featured_image is required (images are mandatory)")
    featured = str(featured).lstrip("/")
    if featured not in art.files:
        raise HandoffError(f"featured_image not in images/: {featured}")
    inline = [p.lstrip("/") for p in INLINE_IMG_RE.findall(body) if not p.startswith("http")]
    missing = [p for p in inline if p not in art.files]
    if missing:
        raise HandoffError(f"inline images missing: {', '.join(missing)}")
    if not inline:
        raise HandoffError("no inline images in body (images are mandatory)")
    for name, data in art.files.items():
        if name.startswith("images/"):
            check_image(name, data)
    fm["status"] = "draft"
    new_text = "---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False) + "---" + body
    art.files["post.md"] = new_text.encode("utf-8")
    return {
        "slug": fm["slug"],
        "sha": art.sha,
        "zip": art.zip_name,
        "featured_image": featured,
        "inline_images": len(inline),
    }


def build_zip(art: Article) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(art.files):
            zf.writestr(name, art.files[name])
    return buf.getvalue()


def write_atomic(inbox: Path, name: str, data: bytes) -> Path:
    """Write the ZIP outside the inbox, then rename it in.

    The pipeline watcher (app/watcher.py) only handles on_created/on_modified
    and rejects a ZIP that is empty when it is first seen. A rename inside the
    inbox is a "moved" event and is ignored; writing in place is seen at size 0.
    Renaming in from a sibling directory that is not watched arrives as a single
    IN_MOVED_TO, which watchdog reports as a created file at its full size.
    """
    inbox.mkdir(parents=True, exist_ok=True)
    staging = inbox.parent / "pr_to_inbox_staging"
    staging.mkdir(parents=True, exist_ok=True)
    tmp = staging / f"{name}.part"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    final = inbox / name
    os.replace(tmp, final)
    return final


class Ledger:
    """Handed-off (slug, sha) pairs. Kept next to the pipeline's var/."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def seen(self, zip_name: str) -> bool:
        return zip_name in self.data

    def handed_off(self) -> int:
        """Number of new drafts created so far (ZIP entries only).

        draft_update records in-place updates under ``<slug>-<sha7>.update``;
        those reuse an existing draft and must not use up the MAX_TOTAL budget.
        """
        return sum(1 for k in self.data if k.endswith(".zip"))

    def add(self, zip_name: str, manifest: dict, pr: int) -> None:
        self.data[zip_name] = {**manifest, "pr": pr}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2))
        os.replace(tmp, self.path)


def run(gh: GitHub, inbox: Path, ledger: Ledger, apply: bool, out=print) -> int:
    handed = 0
    for pr in gh.ready_prs(LABEL_READY):
        num, head = pr["number"], pr["head"]["sha"].lower()
        comments = gh.comments(num)
        rsha = reviewed_sha(comments)
        if not rsha or not head.startswith(rsha):
            last = latest_verdict(comments)
            seen = f"{last[0]} {last[1][:7]}" if last else "なし"
            msg = (f"SKIP: 現在の版 {head[:7]} に有効なPASSがありません"
                   f"（最新の判定: {seen}）。再確認が必要です。")
            out(f"PR #{num}: {msg}")
            if apply:
                gh.comment(num, msg)
            continue
        results = []
        for d in article_dirs(gh.changed_files(num), CONTENT_PREFIX):
            if handed >= MAX_PER_RUN:
                results.append(f"- {d}: HOLD（1回の上限 {MAX_PER_RUN} 本に到達）")
                continue
            art = Article(slug_dir=d, sha=head)
            if ledger.seen(art.zip_name):
                results.append(f"- {d}: 既に投入済み（{art.zip_name}）")
                continue
            if ledger.handed_off() + (0 if apply else handed) >= MAX_TOTAL:
                results.append(f"- {d}: HOLD（累計の上限 {MAX_TOTAL} 本に到達。引き上げはOwner判断）")
                continue
            try:
                art = fetch_article(gh, d, head)
                manifest = normalize_and_validate(art)
            except (HandoffError, KeyError, subprocess.CalledProcessError) as e:
                results.append(f"- {d}: FAIL {e}")
                continue
            if apply:
                write_atomic(inbox, art.zip_name, build_zip(art))
                ledger.add(art.zip_name, manifest, num)
            handed += 1
            results.append(f"- {d}: QUEUED {art.zip_name}（画像: アイキャッチ1＋本文{manifest['inline_images']}）")
        body = f"pr_to_inbox（版 {head[:7]}）\n" + ("\n".join(results) or "- 対象の記事フォルダなし")
        out(f"PR #{num}:\n{body}")
        if apply:
            gh.comment(num, body)
            if results and all(("QUEUED" in r or "既に投入済み" in r) for r in results):
                gh.swap_label(num, LABEL_READY, LABEL_DONE)
    return handed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--inbox", default=os.environ.get("P2I_INBOX", "var/inbox"))
    ap.add_argument("--ledger", default=os.environ.get("P2I_LEDGER", "var/pr_to_inbox.json"))
    ap.add_argument("--apply", action="store_true", help="write ZIPs/comments/labels")
    args = ap.parse_args(argv)
    if args.apply:
        require_lock()
    n = run(GitHub(SOURCE_REPO), Path(args.inbox), Ledger(Path(args.ledger)), args.apply)
    print(f"handed_off={n} apply={args.apply}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
