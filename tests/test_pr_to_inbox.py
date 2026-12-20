"""Tests for scripts/pr_to_inbox.py and scripts/draft_postcheck.py (no network)."""

import io
import sqlite3
import zipfile

import pytest
from PIL import Image

from scripts import draft_postcheck as pc
from scripts import pr_to_inbox as p2i

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
POST = """---
title: テスト記事
slug: test-article
status: publish
featured_image: images/hero.png
---
本文です。

![図](images/fig1.png)
"""


def png_bytes(size=64):
    import os
    im = Image.frombytes("RGB", (size, size), os.urandom(size * size * 3))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


REAL_PNG = png_bytes()


class FakeGH:
    def __init__(self, comments, files=None, post=POST, images=("hero.png", "fig1.png"),
                 image_bytes=None):
        self._comments = comments
        self._files = files or ["content/pilot/test-article/post.md"]
        self._post = post
        self._images = images
        self._image_bytes = image_bytes
        self.posted = []
        self.labels = []

    def ready_prs(self, label):
        return [{"number": 7, "head": {"sha": HEAD}}]

    def comments(self, number):
        return self._comments

    def changed_files(self, number):
        return self._files

    def list_dir(self, path, ref):
        return [{"type": "file", "name": n, "path": f"{path}/{n}"} for n in self._images]

    def file_bytes(self, path, ref):
        assert ref == HEAD
        if path.endswith("post.md"):
            return self._post.encode()
        return self._image_bytes if self._image_bytes is not None else REAL_PNG

    def comment(self, number, body):
        self.posted.append(body)

    def swap_label(self, number, remove, add):
        self.labels.append((remove, add))


def run(tmp_path, gh, apply=True):
    ledger = p2i.Ledger(tmp_path / "ledger.json")
    n = p2i.run(gh, tmp_path / "inbox", ledger, apply, out=lambda *_: None)
    return n, ledger


def test_reviewed_sha_takes_latest():
    assert p2i.reviewed_sha(["REVIEW: PASS 1111111", "x\nREVIEW: PASS abcdef1"]) == "abcdef1"
    assert p2i.reviewed_sha(["looks good"]) is None


def test_later_revise_withdraws_pass():
    assert p2i.reviewed_sha(["REVIEW: PASS abcdef1", "REVIEW: REVISE abcdef1"]) is None
    assert p2i.reviewed_sha(["REVIEW: PASS abcdef1", "REVIEW: BLOCKED 1234567"]) is None
    # a newer PASS after the revision counts again
    assert p2i.reviewed_sha(["REVIEW: PASS 1111111", "REVIEW: REVISE 1111111",
                             "REVIEW: PASS abcdef1"]) == "abcdef1"


def test_withdrawn_pass_is_not_used(tmp_path):
    gh = FakeGH(["REVIEW: PASS abcdef1", "REVIEW: REVISE abcdef1"])
    n, _ = run(tmp_path, gh)
    assert n == 0
    assert "REVISE abcdef1" in gh.posted[0]


@pytest.mark.parametrize("data,reason", [(b"", "too small or empty"),
                                         (b"\x89PNG" + b"0" * 2000, "cannot be decoded")])
def test_empty_or_broken_images_fail(tmp_path, data, reason):
    gh = FakeGH(["REVIEW: PASS abcdef1"], image_bytes=data)
    n, _ = run(tmp_path, gh)
    assert n == 0
    assert reason in gh.posted[0]


def test_happy_path_queues_zip_forces_draft_and_swaps_label(tmp_path):
    gh = FakeGH(["REVIEW: PASS abcdef1"])
    n, ledger = run(tmp_path, gh)
    assert n == 1
    z = tmp_path / "inbox" / "test-article-abcdef1.zip"
    assert z.exists()
    with zipfile.ZipFile(io.BytesIO(z.read_bytes())) as zf:
        names = set(zf.namelist())
        assert names == {"post.md", "images/hero.png", "images/fig1.png"}
        assert "status: draft" in zf.read("post.md").decode()
    assert gh.labels == [("ready-to-draft", "drafted")]
    assert ledger.seen("test-article-abcdef1.zip")


def test_stale_review_is_not_reused(tmp_path):
    gh = FakeGH(["REVIEW: PASS 1234567"])
    n, _ = run(tmp_path, gh)
    assert n == 0
    assert not (tmp_path / "inbox").exists()
    assert "再確認" in gh.posted[0]


def test_rerun_does_not_queue_twice(tmp_path):
    gh = FakeGH(["REVIEW: PASS abcdef1"])
    run(tmp_path, gh)
    n, _ = run(tmp_path, gh)
    assert n == 0
    assert "既に投入済み" in gh.posted[-1]


@pytest.mark.parametrize(
    "post,images,reason",
    [
        (POST.replace("featured_image: images/hero.png\n", ""), ("fig1.png",), "featured_image"),
        (POST, ("hero.png",), "inline images missing"),
        (POST.replace("![図](images/fig1.png)", ""), ("hero.png",), "no inline images"),
    ],
)
def test_images_are_mandatory(tmp_path, post, images, reason):
    gh = FakeGH(["REVIEW: PASS abcdef1"], post=post, images=images)
    n, _ = run(tmp_path, gh)
    assert n == 0
    assert reason in gh.posted[0]
    assert gh.labels == []


def test_dry_run_writes_nothing(tmp_path):
    gh = FakeGH(["REVIEW: PASS abcdef1"])
    n, ledger = run(tmp_path, gh, apply=False)
    assert n == 1
    assert not (tmp_path / "inbox").exists()
    assert gh.posted == [] and gh.labels == []
    assert ledger.data == {}


def test_postcheck_evaluate():
    good = {"status": "draft", "featured_media": 5, "content": {"raw": '<p><img src="a"></p>'}}
    assert pc.evaluate(good, 1) == []
    bad = {"status": "publish", "featured_media": 0, "content": {"raw": "<p>x</p>"}}
    probs = pc.evaluate(bad, 1)
    assert len(probs) == 3


def test_postcheck_waits_until_job_has_post_id(tmp_path, monkeypatch):
    db = tmp_path / "q.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, file_path TEXT, state TEXT, "
                 "wp_post_id INTEGER, wp_url TEXT, last_error TEXT)")
    conn.execute("INSERT INTO jobs (file_path, state) VALUES ('/x/var/inbox/a-abcdef1.zip', 'queued')")
    conn.commit()
    conn.close()
    ledger = p2i.Ledger(tmp_path / "l.json")
    ledger.add("a-abcdef1.zip", {"inline_images": 1}, 7)
    lines = pc.run(ledger, db, {}, None, True, out=lambda *_: None)
    assert "待機" in lines[0]

    conn = sqlite3.connect(db)
    conn.execute("UPDATE jobs SET wp_post_id=390, state='done'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(pc, "fetch_post", lambda *a: {
        "status": "draft", "featured_media": 9, "content": {"raw": "<img><img>"}})
    lines = pc.run(ledger, db, {"base_url": "u", "user": "x", "password": "y"}, None, True,
                   out=lambda *_: None)
    assert "PASS" in lines[0]
    assert ledger.data["a-abcdef1.zip"]["postcheck"]["post_id"] == 390
    # checked entries are not checked again
    assert pc.run(ledger, db, {}, None, True, out=lambda *_: None) == []


# --- check_image: fail closed (GPT 12/14 reproduction: no-Pillow fallback let junk through) ---

def _jpeg_bytes(size=64):
    import os
    im = Image.frombytes("RGB", (size, size), os.urandom(size * size * 3))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


PNG_SIG = b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("name,data,reason", [
    ("a.png", PNG_SIG + b"X" * 2048, "cannot be decoded"),
    ("a.jpg", b"X" * 2048, "cannot be decoded"),
    ("a.png", REAL_PNG[: len(REAL_PNG) // 2], "cannot be decoded"),  # truncated
    ("a.png", _jpeg_bytes(), "does not match extension"),
])
def test_check_image_rejects_junk(name, data, reason):
    with pytest.raises(p2i.HandoffError, match=reason):
        p2i.check_image(name, data)


def test_check_image_accepts_real_png_and_jpeg():
    p2i.check_image("hero.png", REAL_PNG)
    p2i.check_image("photo.jpg", _jpeg_bytes())


@pytest.mark.parametrize("name,data", [
    ("a.png", PNG_SIG + b"X" * 2048),
    ("a.jpg", b"X" * 2048),
    ("a.png", REAL_PNG),  # even a real image: without Pillow we cannot prove it
])
def test_check_image_fails_closed_without_pillow(monkeypatch, name, data):
    import sys
    monkeypatch.setitem(sys.modules, "PIL", None)  # makes `from PIL import Image` raise ImportError
    with pytest.raises(p2i.HandoffError, match="Pillow is required"):
        p2i.check_image(name, data)


def test_article_dirs_any_depth_ignores_week_folder_files():
    files = [
        "work/2026-12-first-week/README.md",
        "work/2026-12-first-week/manifest.json",
        "work/2026-12-first-week/a-slug/brief.md",
        "work/2026-12-first-week/a-slug/images/hero.png",
        "work/2026-12-first-week/a-slug/post.md",
        "work/2026-12-first-week/b-slug/images/fig.png",
        "content/pilot/c-slug/post.md",
        "work/post.md",
    ]
    assert p2i.article_dirs(files, "work") == [
        "work/2026-12-first-week/a-slug",
        "work/2026-12-first-week/b-slug",
    ]
    assert p2i.article_dirs(files, "content/pilot") == ["content/pilot/c-slug"]


def test_total_cap_holds_across_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(p2i, "MAX_TOTAL", 1)
    gh = FakeGH(["REVIEW: PASS abcdef1"])
    n, _ = run(tmp_path, gh)
    assert n == 1
    gh2 = FakeGH(["REVIEW: PASS abcdef1"],
                 files=["content/pilot/test-article/post.md", "content/pilot/other/post.md"])
    n2, ledger = run(tmp_path, gh2)
    assert n2 == 0
    assert "既に投入済み" in gh2.posted[-1]
    assert "累計の上限 1 本" in gh2.posted[-1]
    assert len(ledger.data) == 1
    assert gh2.labels == []  # held article keeps the PR in ready-to-draft


def test_total_cap_in_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(p2i, "MAX_TOTAL", 1)
    gh = FakeGH(["REVIEW: PASS abcdef1"],
                files=["content/pilot/test-article/post.md", "content/pilot/other/post.md"])
    lines = []
    n = p2i.run(gh, tmp_path / "inbox", p2i.Ledger(tmp_path / "l.json"), False, out=lines.append)
    assert n == 1
    assert "累計の上限 1 本" in lines[-1]



def test_update_records_do_not_use_the_total_cap(tmp_path, monkeypatch):
    """draft_update writes <slug>-<sha7>.update entries; only new drafts count."""
    import json as _json
    monkeypatch.setattr(p2i, "MAX_TOTAL", 2)
    lp = tmp_path / "l.json"
    lp.write_text(_json.dumps({
        "old-1111111.zip": {"slug": "old", "pr": 1, "postcheck": {"post_id": 426}},
        "old-2222222.update": {"slug": "old", "pr": 1, "postcheck": {"post_id": 426}},
    }))
    gh = FakeGH(["REVIEW: PASS abcdef1"])
    lines = []
    n = p2i.run(gh, tmp_path / "inbox", p2i.Ledger(lp), False, out=lines.append)
    assert n == 1
    assert "QUEUED" in lines[-1]
    assert p2i.Ledger(lp).handed_off() == 1

# --- one lock + one log for both steps (GPT 12/15 review of the cron line) ---

import os as _os
import subprocess as _sp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRAPPER = ROOT / "scripts" / "run_handoff.sh"


def test_apply_refused_without_wrapper(monkeypatch):
    monkeypatch.delenv(p2i.LOCK_ENV, raising=False)
    with pytest.raises(SystemExit) as e:
        p2i.main(["--apply"])
    assert "run_handoff.sh" in str(e.value)
    with pytest.raises(SystemExit):
        pc.main(["--apply"])


def _fake_python(tmp_path, fail_first=False):
    fake = tmp_path / "fakepy"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'echo "out $2 $3 lock=$P2I_LOCK_HELD"\n'
        'echo "err $2" >&2\n'
        + ('[ "$2" = scripts.pr_to_inbox ] && exit 3\n' if fail_first else "")
        + "exit 0\n"
    )
    fake.chmod(0o755)
    return fake


def _run_wrapper(tmp_path, *args, fail_first=False):
    env = {**_os.environ, "P2I_PYTHON": str(_fake_python(tmp_path, fail_first)),
           "P2I_LOCK": str(tmp_path / "l.lock"), "P2I_LOG": str(tmp_path / "log" / "h.log")}
    env.pop("P2I_LOCK_HELD", None)
    r = _sp.run(["bash", str(WRAPPER), *args], env=env, capture_output=True, text=True)
    return r, (tmp_path / "log" / "h.log")


def test_wrapper_logs_both_steps_stdout_and_stderr(tmp_path):
    r, log = _run_wrapper(tmp_path, "--apply")
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
    text = log.read_text()
    for s in ("start mode=--apply", "out scripts.pr_to_inbox --apply lock=1",
              "err scripts.pr_to_inbox", "out scripts.draft_postcheck --apply lock=1",
              "err scripts.draft_postcheck", "out scripts.draft_update --apply lock=1",
              "end pr_to_inbox=0 draft_postcheck=0 draft_update=0"):
        assert s in text


def test_wrapper_dry_run_by_default_and_rejects_unknown_args(tmp_path):
    r, log = _run_wrapper(tmp_path)
    assert r.returncode == 0
    assert "start mode=dry-run" in log.read_text()
    assert "--apply" not in log.read_text()
    r, _ = _run_wrapper(tmp_path, "--force")
    assert r.returncode == 2


def test_wrapper_rejects_extra_args_and_runs_nothing(tmp_path):
    for args in (("--apply", "--unexpected"), ("--apply", "--apply"), ("", "--apply")):
        r, log = _run_wrapper(tmp_path, *args)
        assert r.returncode == 2, args
        assert "usage" in r.stderr
        assert not log.exists() or "start mode" not in log.read_text()


def test_wrapper_runs_postcheck_after_failed_handoff_and_fails(tmp_path):
    r, log = _run_wrapper(tmp_path, fail_first=True)
    assert r.returncode != 0
    assert "end pr_to_inbox=3 draft_postcheck=0 draft_update=0" in log.read_text()


def test_wrapper_skips_when_lock_is_held(tmp_path):
    lock = tmp_path / "l.lock"
    holder = _sp.Popen(["flock", str(lock), "sleep", "5"])
    try:
        import time
        for _ in range(50):
            if _sp.run(["flock", "-n", str(lock), "true"]).returncode != 0:
                break
            time.sleep(0.05)
        r, log = _run_wrapper(tmp_path, "--apply")
        assert r.returncode == 75
        text = log.read_text()
        assert "skip: locked" in text and "out scripts" not in text
    finally:
        holder.kill()
        holder.wait()


def test_write_atomic_stages_outside_inbox(tmp_path):
    inbox = tmp_path / "var" / "inbox"
    out = p2i.write_atomic(inbox, "a-1234567.zip", b"x" * 10)
    assert out == inbox / "a-1234567.zip" and out.read_bytes() == b"x" * 10
    assert sorted(p.name for p in inbox.iterdir()) == ["a-1234567.zip"]
    staging = tmp_path / "var" / "pr_to_inbox_staging"
    assert staging.is_dir() and list(staging.iterdir()) == []
