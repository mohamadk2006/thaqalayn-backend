"""The page around every /admin page (app/api/admin_page.html)."""
import json
import re

import pytest

from app.api import admin


@pytest.fixture
def drafts_root(tmp_path, monkeypatch):
    monkeypatch.setattr(admin, "_drafts_root", lambda: tmp_path)
    return tmp_path


def _page(*args) -> str:
    return admin._render(*args).body.decode()


def test_every_menu_entry_can_be_the_open_one(drafts_root):
    keys = re.findall(r'data-nav="(\w+)"', _page("x", ""))
    assert len(keys) == 10
    for key in keys:
        assert _page("x", "", key).count('aria-current="page"') == 1
    assert 'aria-current="page"' not in _page("x", "")


def test_the_title_is_escaped_and_nothing_is_left_to_fill(drafts_root):
    page = _page("<b>{{body}}", "<p>{{title}}</p>")
    assert "<title>&lt;b&gt;{{body}}</title>" in page and "<p>{{title}}</p>" in page
    assert "{{" not in _page("x", "")


def test_the_menu_counts_the_books_waiting_for_review(drafts_root):
    assert 'class="count"' not in _page("x", "")
    for i, status in enumerate(("submitted", "submitted", "editing")):
        folder = drafts_root / "drafts" / f"20270101-00000{i}"
        folder.mkdir(parents=True)
        (folder / "draft.json").write_text(json.dumps({"status": status}))
    assert '<span class="count">2</span>' in _page("x", "")
