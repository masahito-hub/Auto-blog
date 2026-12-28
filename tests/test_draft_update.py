"""Tests for scripts/draft_update.py (no network)."""
import io
import os

import pytest
from PIL import Image

from scripts import draft_update as du
from scripts import pr_to_inbox as p2i

OLD = "1111111111111111111111111111111111111111"
NEW = "abcdef1234567890abcdef1234567890abcdef12"
D = "work/w/test-article"


def png(seed=0):
    import random
    im = Image.frombytes("RGB", (40, 40), random.Random(seed).randbytes(40 * 40 * 3))
    b = io.BytesIO()
    im.save(b, format="PNG")
    return b.getvalue()


POST = """---
title: 新しいタイトル
slug: test-article
description: 新しい説明
featured_image: images/hero.png
---
**要点**を太字にしました。

![図](images/fig1.png)
"""


class GH:
    def __init__(self, comments, images_new=None):
        self._c = comments
        self.imgs = {OLD: {"hero.png": png(1), "fig1.png": png(2)},
                     NEW: images_new or {"hero.png": png(1), "fig1.png": png(2)}}
        self.posted, self.labels = [], []

    def ready_prs(self, label):
        assert label == du.LABEL_UPDATE
        return [{"number": 102, "head": {"sha": NEW}}]

    def comments(self, n):
        return self._c

    def changed_files(self, n):
        return [f"{D}/post.md"]

    def list_dir(self, path, ref):
        return [{"type": "file", "name": k, "path": f"{path}/{k}"} for k in self.imgs[ref]]

    def file_bytes(self, path, ref):
        if path.endswith("post.md"):
            return POST.encode()
        return self.imgs[ref][path.rsplit("/", 1)[1]]

    def comment(self, n, body):
        self.posted.append(body)

    def swap_label(self, n, a, b):
        self.labels.append((a, b))


class WP:
    def __init__(self, status="draft"):
        self.post = {"status": status, "featured_media": 424, "modified": "2026-12-20T10:00:00",
                     "title": {"raw": "古いタイトル"}, "excerpt": {"raw": "古い説明"},
                     "content": {"raw": '<p>old</p><img src="https://x/wp-content/uploads/label-check.png">'}}
        self.sent = None

    def get(self, pid):
        assert pid == 426
        return self.post

    def update(self, pid, payload):
        self.sent = payload
        self.post = {**self.post, "status": payload["status"], "modified": "2026-12-21T10:00:00",
                     "title": {"raw": payload["title"]}, "excerpt": {"raw": payload["excerpt"]},
                     "content": {"raw": payload["content"]}}
        return self.post


@pytest.fixture
def ledger(tmp_path):
    lg = p2i.Ledger(tmp_path / "l.json")
    lg.add(f"test-article-{OLD[:7]}.zip",
           {"slug": "test-article", "sha": OLD, "inline_images": 1,
            "postcheck": {"post_id": 426, "verdict": "PASS",
                          "modified": "2026-12-20T10:00:00"}}, 102)
    return lg


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(du, "CONTENT_PREFIX", "work")
    os.environ.setdefault("WP_BASE_URL", "https://example.invalid")


def test_updates_same_post_id_keeps_images_and_draft(ledger):
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}"]), WP()
    lines = du.run(gh, wp, ledger, apply=True, out=lambda *_: None)
    assert "UPDATED 下書きID 426" in lines[0] and "PASS" in lines[0]
    assert wp.sent["status"] == "draft"
    assert "featured_media" not in wp.sent and "slug" not in wp.sent
    assert "https://x/wp-content/uploads/label-check.png" in wp.sent["content"]
    assert "<strong>要点</strong>" in wp.sent["content"]
    assert wp.sent["title"] == "新しいタイトル"
    assert gh.labels == [("ready-to-update", "drafted")]
    assert f"test-article-{NEW[:7]}.update" in ledger.data
    assert ledger.data[f"test-article-{NEW[:7]}.update"]["postcheck"]["modified"] == "2026-12-21T10:00:00"
    backups = list((ledger.path.parent / "draft_update_backup").glob("426-*.json"))
    assert len(backups) == 1 and "old" in backups[0].read_text()


def test_dry_run_sends_nothing(ledger):
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}"]), WP()
    lines = du.run(gh, wp, ledger, apply=False, out=lambda *_: None)
    assert "UPDATE予定" in lines[0]
    assert wp.sent is None and gh.posted == [] and gh.labels == []
    assert not (ledger.path.parent / "draft_update_backup").exists()


def test_refuses_without_valid_pass(ledger):
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}", f"REVIEW: REVISE {NEW[:7]}"]), WP()
    lines = du.run(gh, wp, ledger, apply=True, out=lambda *_: None)
    assert "SKIP" in lines[0] and wp.sent is None


def test_refuses_when_images_changed(ledger):
    gh = GH([f"REVIEW: PASS {NEW[:7]}"], images_new={"hero.png": png(1), "fig1.png": png(9)})
    wp = WP()
    lines = du.run(gh, wp, ledger, apply=True, out=lambda *_: None)
    assert "画像が前の版と違う" in lines[0] and wp.sent is None


def test_refuses_published_post(ledger):
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}"]), WP(status="publish")
    lines = du.run(gh, wp, ledger, apply=True, out=lambda *_: None)
    assert "下書き以外は更新しない" in lines[0] and wp.sent is None


def test_refuses_without_previous_handoff(tmp_path):
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}"]), WP()
    lines = du.run(gh, wp, p2i.Ledger(tmp_path / "empty.json"), apply=True, out=lambda *_: None)
    assert "台帳にない" in lines[0] and wp.sent is None


def test_apply_needs_wrapper(monkeypatch):
    monkeypatch.delenv(p2i.LOCK_ENV, raising=False)
    with pytest.raises(SystemExit):
        du.main(["--apply"])


CARD = ('<div class="easyLink-box"><a href="//af.moshimo.com/x"><img src="//thumbnail.image.rakuten.co.jp/p.jpg" alt="商品"></a></div>\n'
        '<img src="//i.moshimo.com/af/i/impression?x=1" width="1" height="1" alt="">\n')


def test_affiliate_card_images_are_not_counted(ledger, monkeypatch):
    """A draft that already holds a product card (external <img> and a 1x1 pixel)
    can still be updated: only /wp-content/uploads/ images are matched."""
    post = POST + "\n" + CARD
    gh, wp = GH([f"REVIEW: PASS {NEW[:7]}"]), WP()
    monkeypatch.setattr(gh, "file_bytes",
                        lambda path, ref: post.encode() if path.endswith("post.md")
                        else gh.imgs[ref][path.rsplit("/", 1)[1]])
    wp.post["content"]["raw"] = (wp.post["content"]["raw"] + CARD)
    lines = du.run(gh, wp, ledger, apply=True, out=lambda *_: None)
    assert "UPDATED 下書きID 426" in lines[0], lines
    sent = wp.sent["content"]
    assert "https://x/wp-content/uploads/label-check.png" in sent
    assert "//thumbnail.image.rakuten.co.jp/p.jpg" in sent
    assert "//i.moshimo.com/af/i/impression?x=1" in sent
    assert sent.count("<img") == 3


def test_build_payload_ignores_external_images_in_draft():
    files = {"post.md": (POST + "\n" + CARD).encode(), "images/hero.png": png(1),
             "images/fig1.png": png(2)}
    raw = '<img src="https://x/wp-content/uploads/fig1.png">' + CARD
    payload, n = du.build_payload(files, raw)
    assert n == 1
    assert "https://x/wp-content/uploads/fig1.png" in payload["content"]
