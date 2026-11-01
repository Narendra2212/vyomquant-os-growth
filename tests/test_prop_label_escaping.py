"""Property 10: label escaping round trip.

Feature: unified-platform-integration
Property 10: Label escaping round trip
Validates: Requirements 2.12
"""
import html as htmllib
from html.parser import HTMLParser

from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import ui
from growth_api.app.auth import CURRENT_USER, REQUEST_CTX, RequestCtx

from nav_strategies import LABELS, entries, registries


class SidebarText(HTMLParser):
    """Collects the text content of sidebar rows, so escaping can be checked by parsing."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_sidebar = False
        self.depth = 0
        self.texts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "nav" and attrs.get("id") == "sidebar":
            self.in_sidebar = True
        elif self.in_sidebar and tag in ("a", "span"):
            self.depth += 1

    def handle_endtag(self, tag):
        if tag == "nav":
            self.in_sidebar = False

    def handle_data(self, data):
        if self.in_sidebar and data.strip():
            self.texts.append(data.strip())


@settings(max_examples=75, deadline=None)
@given(registry=registries(min_size=1))
def test_label_text_survives_escaping(registry):
    """Parsing the sidebar back out returns each label unchanged."""
    import growth_api.app.nav as navmod

    CURRENT_USER.set({"id": 1, "email": "a@b.c", "name": "Tester", "role": "owner"})
    REQUEST_CTX.set(RequestCtx("/admin", frozenset()))
    groups, active = navmod.build_nav("owner", path="/admin", pending=0, registry=registry)
    rows = "".join(ui._render_item(i, active) for g in groups for i in g.items)
    body = "<nav id=sidebar>" + rows + "</nav>"
    parser = SidebarText()
    parser.feed(body)
    seen = set(parser.texts)
    for entry in registry:
        assert entry.label.strip() in seen or entry.label.strip() == "", entry.label


@settings(max_examples=100, deadline=None)
@given(label=LABELS)
def test_esc_round_trips_and_neutralises_metacharacters(label):
    escaped = ui.esc(label)
    assert htmllib.unescape(escaped) == label
    for ch in ("<", ">"):
        assert ch not in escaped or ch not in label


@settings(max_examples=75, deadline=None)
@given(entry=entries(tier="declared"))
def test_backlog_reason_is_escaped_in_the_title(entry):
    import growth_api.app.nav as navmod

    item = navmod._product_item(entry)
    rendered = ui._render_item(item, "")
    assert "<script" not in rendered.lower()
    if item.title:
        assert ui.esc(item.title) in rendered
