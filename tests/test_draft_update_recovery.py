# ruff: noqa: F811  (pytest fixtures imported from test_draft_update)
"""draft_update: behaviour after an unknown result (timeout) or a failed postcheck."""
import pytest
import requests

from scripts import draft_update as du
from tests.test_draft_update import GH, NEW, WP, _env, ledger  # noqa: F401  (fixtures)

PASS = [f"REVIEW: PASS {NEW[:7]}"]


class TimeoutAfterWrite(WP):
    """WordPress applies the update but the response never arrives."""
    def update(self, pid, payload):
        super().update(pid, payload)
        raise requests.Timeout("read timed out")


def quiet(*_):
    return None


def test_timeout_then_manual_edit_is_not_overwritten(ledger):
    gh, wp = GH(PASS), TimeoutAfterWrite()
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert "FAIL" in lines[0] and gh.labels == []
    # Someone fixes the draft by hand before the next run
    wp.post = {**wp.post, "content": {"raw": "<p>hand edit</p>" + wp.post["content"]["raw"]},
               "modified": "2026-12-22T09:00:00"}
    wp.__class__ = WP
    wp.sent = None
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is None, "the hand edit was overwritten by a blind resend"
    assert "FAIL" in lines[0]


def test_timeout_already_applied_is_recorded_without_resend(ledger):
    gh, wp = GH(PASS), TimeoutAfterWrite()
    du.run(gh, wp, ledger, apply=True, out=quiet)
    wp.__class__ = WP
    wp.sent = None
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is None, "already applied content was sent again"
    assert "反映済み" in lines[0]
    assert f"test-article-{NEW[:7]}.update" in ledger.data


def test_failed_postcheck_is_not_turned_into_done(ledger):
    gh, wp = GH(PASS), WP()
    wp.post = {**wp.post, "featured_media": 0}   # postcheck will FAIL (no eyecatch)
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert "FAIL" in lines[0] and gh.labels == []
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert gh.labels == [], "a FAIL ledger entry was reported as 'same version' and labelled done"


def _legacy(ledger):
    for e in ledger.data.values():
        e["postcheck"].pop("modified", None)


def test_legacy_entry_without_modified_is_refused_when_content_differs(ledger):
    _legacy(ledger)
    gh, wp = GH(PASS), WP()
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is None and "上書きしない" in lines[0]


class GHOld(GH):
    """The previous version has a different body."""
    def file_bytes(self, path, ref):
        b = super().file_bytes(path, ref)
        if path.endswith("post.md") and ref != NEW:
            b = b.replace("**要点**を太字にしました。".encode(), "要点（旧）".encode())
        return b


def test_legacy_entry_passes_when_draft_still_holds_previous_version(ledger):
    _legacy(ledger)
    gh, wp = GHOld(PASS), WP()
    old_payload, _ = du.build_payload(du.fetch_article(gh, "work/w/test-article", "1" * 40).files,
                                      wp.post["content"]["raw"])
    wp.post = {**wp.post, "content": {"raw": old_payload["content"]},
               "title": {"raw": old_payload["title"]}, "excerpt": {"raw": old_payload["excerpt"]}}
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is not None and "UPDATED" in lines[0]


def _draft_with_previous_version(gh, wp):
    old_payload, _ = du.build_payload(du.fetch_article(gh, "work/w/test-article", "1" * 40).files,
                                      wp.post["content"]["raw"])
    wp.post = {**wp.post, "modified": "2026-12-22T08:00:00",
               "content": {"raw": old_payload["content"]},
               "title": {"raw": old_payload["title"]}, "excerpt": {"raw": old_payload["excerpt"]}}


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("field", ["title", "excerpt"])
def test_title_or_excerpt_only_hand_edit_is_not_overwritten(ledger, field, legacy):
    if legacy:
        _legacy(ledger)
    gh, wp = GHOld(PASS), WP()
    _draft_with_previous_version(gh, wp)
    wp.post[field] = {"raw": "手で直した" + field}          # body untouched, modified moved
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is None and "上書きしない" in lines[0]
    assert gh.labels == [] and f"test-article-{NEW[:7]}.update" not in ledger.data


@pytest.mark.parametrize("field", ["title", "excerpt", "content"])
def test_missing_field_is_unknown_and_stops(ledger, field):
    gh, wp = GH(PASS), TimeoutAfterWrite()
    du.run(gh, wp, ledger, apply=True, out=quiet)             # WP saved it, response lost
    wp.__class__ = WP
    wp.sent = None
    wp.post = {k: v for k, v in wp.post.items() if k != field}
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    # a missing body already fails at the image check; title/excerpt fail as unknown
    assert wp.sent is None and "FAIL" in lines[0] and "反映済み" not in lines[0]
    if field != "content":
        assert "状態不明" in lines[0]
    assert gh.labels == [] and f"test-article-{NEW[:7]}.update" not in ledger.data


def test_recovered_entry_requires_all_three_fields(ledger):
    gh, wp = GH(PASS), TimeoutAfterWrite()
    du.run(gh, wp, ledger, apply=True, out=quiet)
    wp.__class__ = WP
    wp.sent = None
    wp.post["title"] = {"raw": "別の題名"}                    # body equals new, title differs
    lines = du.run(gh, wp, ledger, apply=True, out=quiet)
    assert wp.sent is None and "反映済み" not in lines[0]
    assert ledger.data.get(f"test-article-{NEW[:7]}.update") is None
