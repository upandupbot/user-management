"""Page copy rules: no em dashes in text people see, and the step 2 and 3
explainers stay removed."""
import re

from swap_assignee import web


def _visible_page():
    page = web.render_index_html("/user-management", "")
    page = re.sub(r"<!--.*?-->", "", page, flags=re.S)       # HTML comments
    page = re.sub(r"/\*.*?\*/", "", page, flags=re.S)         # CSS / JS block comments
    page = re.sub(r"(?m)^\s*//.*$", "", page)                 # JS line comments
    return page


def test_no_em_dashes_in_page_text():
    lines = [ln.strip() for ln in _visible_page().splitlines() if "—" in ln]
    assert not lines, lines


def test_step_explainers_removed():
    page = _visible_page()
    for gone in ("Fewer boards, quicker search", "tick the ones to search", "pre-ticked",
                 " ticked)", "toLocaleString()} cards", "Ticking everything",
                 "r.phases || []", "fields` : ''"):
        assert gone not in page, gone
    assert "Tick the roles they hold, such as Account Manager." in page


def test_add_boards_button_searches_again_and_keeps_roles():
    page = _visible_page()
    assert "Add these boards and search again" in page
    assert "function applySelection" in page and "_pendingRestore" in page
