"""Check WordPress drafts created from pr_to_inbox handoffs.

For every ZIP in the pr_to_inbox ledger that is not yet checked:
  - find the pipeline job (queue DB, matched by file name) and its wp_post_id
  - read the post from the WordPress REST API (context=edit, same credentials
    the pipeline already uses)
  - accept only if: status == draft, featured_media is set, and the body holds
    at least as many <img> tags as the article's inline images
  - comment the result on the source PR; send one Slack message per run if
    anything was checked

The pipeline only warns when the featured image upload fails (publisher.py),
so this check is what makes "images are mandatory" hold after posting.

Read-only towards WordPress. Default is a dry run; ``--apply`` writes the PR
comments, the ledger update and the Slack message. Run from the pipeline
directory with its venv so ``app.config`` loads the existing .env.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.pr_to_inbox import SOURCE_REPO, GitHub, Ledger  # noqa: E402

IMG_RE = re.compile(r"<img\b", re.IGNORECASE)


def job_for(db_path: Path, zip_name: str) -> dict | None:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT id, state, wp_post_id, wp_url, last_error FROM jobs "
            "WHERE file_path LIKE ? ORDER BY id DESC LIMIT 1",
            (f"%{zip_name}",),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def evaluate(post: dict, expected_inline: int) -> list[str]:
    problems = []
    if post.get("status") != "draft":
        problems.append(f"status={post.get('status')}（draftではない）")
    if not post.get("featured_media"):
        problems.append("アイキャッチ未設定")
    raw = (post.get("content") or {}).get("raw") or (post.get("content") or {}).get("rendered", "")
    n_img = len(IMG_RE.findall(raw))
    if n_img < expected_inline:
        problems.append(f"本文の画像 {n_img} < 期待 {expected_inline}")
    return problems


def fetch_post(base_url: str, user: str, password: str, post_id: int) -> dict:
    r = requests.get(
        f"{base_url.rstrip('/')}/wp-json/wp/v2/posts/{post_id}",
        params={"context": "edit"},
        auth=(user, password),
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def run(ledger: Ledger, db_path: Path, wp: dict, gh: GitHub | None, apply: bool,
        slack_url: str | None, out=print) -> list[str]:
    lines = []
    for zip_name, entry in ledger.data.items():
        if entry.get("postcheck"):
            continue
        job = job_for(db_path, zip_name)
        if not job or not job.get("wp_post_id"):
            state = job["state"] if job else "未登録"
            lines.append(f"- {zip_name}: 待機（job={state}）")
            continue
        try:
            post = fetch_post(wp["base_url"], wp["user"], wp["password"], job["wp_post_id"])
            problems = evaluate(post, int(entry.get("inline_images", 1)))
        except requests.RequestException as e:
            lines.append(f"- {zip_name}: 確認失敗（{type(e).__name__}）。次回再確認")
            continue
        verdict = "PASS" if not problems else "FAIL " + "／".join(problems)
        line = f"- {zip_name}: 下書きID {job['wp_post_id']} → {verdict}"
        lines.append(line)
        if apply:
            entry["postcheck"] = {"post_id": job["wp_post_id"], "verdict": verdict}
            ledger.add(zip_name, {k: v for k, v in entry.items() if k != "pr"}, entry["pr"])
            if gh:
                gh.comment(entry["pr"], f"draft_postcheck\n{line}")
    for line in lines:
        out(line)
    checked = [ln for ln in lines if "→" in ln]
    if apply and slack_url and checked:
        requests.post(slack_url, json={"text": "下書き投入の事後確認\n" + "\n".join(checked)},
                      timeout=15)
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ledger", default=os.environ.get("P2I_LEDGER", "var/pr_to_inbox.json"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    from app.config import settings  # loads the pipeline's existing .env

    wp = {"base_url": settings.wp_base_url, "user": settings.wp_user,
          "password": settings.wp_app_password}
    run(Ledger(Path(args.ledger)), Path(settings.db_path), wp, GitHub(SOURCE_REPO),
        args.apply, settings.slack_webhook_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
