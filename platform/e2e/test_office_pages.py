"""Word, Excel and PowerPoint preview as printed pages: a text selection is quoted and asked about."""

import json
import re
import time
import uuid

import httpx
import pytest

from .conftest import PLATFORM
from .test_portal import _send, _start_conversation, _wait_for_turns

pytestmark = pytest.mark.e2e
FIXTURES = PLATFORM.parent / "vendor/office-suite/runtime/fixtures"
# kind, fixture, a word printed on the first page, the locator that page carries
CASES = [
    ("docx", "report.docx", "Revenue", "page:1"),
    ("xlsx", "budget.xlsx", "Region", "page:1"),
    ("pptx", "launch.pptx", "Product", "slide:1"),
]


def _manifest_of(page, stack, name):
    """What the API recorded for this file's preview: the render's own account of what it produced."""
    try:
        files = page.request.get(stack.portal + "/api/v1/files").json()
        hit = next((f for f in files if f["filename"] == name), None)
        if not hit:
            return "<no file row>"
        detail = page.request.get(stack.portal + f"/api/v1/files/{hit['id']}")
        preview = ((detail.json().get("meta") or {}).get("preview")) or {}
        shown = {k: preview.get(k) for k in ("status", "kind", "pdf", "page_count", "pages", "reason")}
        return json.dumps(shown, ensure_ascii=False)[:400] + f" | pages_text={len(preview.get('pages_text') or [])}"
    except Exception as exc:  # a diagnostic must never mask the real failure
        return f"<manifest unavailable: {exc}>"


def _tabs(page):
    """What the pane is showing: every open tab and which one is on screen."""
    return page.evaluate(
        """() => [...document.querySelectorAll('.preview-pane .pane-tab-name')].map(
             (t) => [t.textContent, t.getAttribute('aria-selected')]).concat(
             [...document.querySelectorAll('.pdf-scroll')].map((s) => ['scroll', s.getAttribute('aria-label')]))"""
    )


def _paged(page, stack, name):
    """The server render: the printed PDF whose text layer is the selectable document."""
    scroll = page.locator(f'.pdf-scroll[aria-label="{name}"]')
    end = time.monotonic() + 120
    while not scroll.locator(".react-pdf__Page__textContent span").count():
        if time.monotonic() > end:
            surface = page.locator(".preview-pane, .viewer").first
            raise AssertionError(
                f"The server render did not open for {name}: tabs={_tabs(page)} "
                f"pane={surface.inner_text()[:160]!r} manifest={_manifest_of(page, stack, name)}"
            )
        page.wait_for_timeout(250)
    return page.locator(".pdf-preview").filter(has=page.locator(f'.pdf-scroll[aria-label="{name}"]'))


def _select(pane, needle):
    """Select real text in the printed page; the actions come from that selection."""
    from playwright.sync_api import expect

    # Case and word exact: "revenue" in the middle of a sentence is not the heading a case names.
    span = pane.locator(".react-pdf__Page__textContent span").filter(has_text=re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)")).first
    expect(span).to_be_visible(timeout=60000)
    span.select_text()
    bar = pane.locator(".pdf-selection-bar")
    expect(bar).to_be_visible(timeout=15000)
    return bar


def _open_attachment(page, stack, kind, name, prompt):
    """Attach the fixture, open its preview from the user's turn, and wait for the printed page."""
    page.set_input_files(".composer-box input[type=file]", str(FIXTURES / name))
    _start_conversation(page, prompt, "test-office-vision")
    _wait_for_turns(page, 1)
    chip = page.locator(".turn .attach-chip.open").first
    filename = chip.inner_text().strip()
    chip.click()
    return filename, _paged(page, stack, filename)


def _last_turn(page, stack):
    cid = page.url.rsplit("/", 1)[-1]
    return page.request.get(f"{stack.portal}/api/v1/conversations/{cid}").json()["turns"][-1]


@pytest.mark.parametrize("kind,name,needle,at", CASES)
def test_a_printed_page_selection_is_quoted_into_the_composer(logged_in, stack, kind, name, needle, at):
    from playwright.sync_api import expect

    page = logged_in
    _filename, pane = _open_attachment(page, stack, kind, name, "页面引用验收")
    bar = _select(pane, needle)
    bar.get_by_role("button", name="引用").click()
    expect(page.locator(".composer-box .quote-chip")).to_be_visible(timeout=15000)
    _send(page, "请解释这段引用")
    _wait_for_turns(page, 2)
    expect(page.locator(".turn .quote-chip").last).to_contain_text(needle)
    turn = _last_turn(page, stack)
    refs = turn["doc_refs"]
    assert len(refs) == 1, refs
    assert refs[0]["at"] == at, refs
    # The quote is the text the browser read off that page, and the API checked it against the render.
    assert needle in refs[0]["quote"], refs
    assert "unavailable" not in page.locator(".turn").last.inner_text()


@pytest.mark.parametrize("kind,name,needle,at", CASES)
def test_a_printed_page_selection_can_ask_in_the_viewer(logged_in, stack, kind, name, needle, at):
    from playwright.sync_api import expect

    page = logged_in
    _filename, pane = _open_attachment(page, stack, kind, name, "页面提问验收")
    bar = _select(pane, needle)
    bar.get_by_role("textbox", name="就所选内容提问").fill("这一页说的是什么？")
    bar.get_by_role("button", name="提问", exact=True).click()
    _wait_for_turns(page, 2)
    turn = page.locator(".turn").last
    expect(turn).to_contain_text("这一页说的是什么？")
    expect(turn.locator(".quote-chip")).to_have_count(1)
    sent = _last_turn(page, stack)
    assert len(sent["doc_refs"]) == 1, sent["doc_refs"]
    assert sent["doc_refs"][0]["at"] == at, sent["doc_refs"]
    # the question left from the viewer, not from a composer holding a quote
    expect(page.locator(".composer-box .quote-chip")).to_have_count(0)


@pytest.mark.parametrize("kind,name,needle,at", CASES)
def test_the_library_draws_the_server_render(logged_in, stack, tmp_path, kind, name, needle, at):
    from playwright.sync_api import expect

    from .test_library_ui import _open, _upload

    page = logged_in
    filename = f"pages-{uuid.uuid4().hex[:8]}.{kind}"
    _upload(page, stack, tmp_path, filename, (FIXTURES / name).read_bytes())
    viewer = _open(page, filename)
    pane = _paged(page, stack, filename)
    expect(pane.locator(".pdf-page").first).to_be_visible()
    file = next(item for item in page.request.get(stack.portal + "/api/v1/files").json() if item["filename"] == filename)
    metadata = page.request.get(stack.portal + f"/api/v1/files/{file['id']}")
    assert metadata.ok, metadata.text()
    preview = metadata.json()["meta"]["preview"]
    assert preview["pdf"] == "document.pdf", preview
    # The page text is what makes a citation from that page checkable, so the render has to carry it.
    assert preview["pages_text"], preview
    assert re.search(r"[\w\u4e00-\u9fff]", "".join(preview["pages_text"])), preview
    viewer.get_by_role("button", name="关闭预览", exact=True).click()


def test_a_citation_opens_the_printed_page_it_names(logged_in, stack, tmp_path):
    """A Word citation names a printed page: the preview opens there, not at the start of the document."""
    from docx import Document
    from playwright.sync_api import expect

    page = logged_in
    doc = Document()
    doc.add_paragraph("第一页的正文")
    doc.add_page_break()
    doc.add_paragraph("第二页的正文")
    name = f"citation-{uuid.uuid4().hex[:6]}.docx"
    doc.save(tmp_path / name)
    page.goto(stack.portal + "/files")
    page.set_input_files("input[type=file]", str(tmp_path / name))
    page.locator(".lib-row", has_text=name).get_by_role("link", name=f"下载 {name}", exact=True).wait_for(timeout=30000)
    file = next(item for item in page.request.get(stack.portal + "/api/v1/files").json() if item["filename"] == name)
    try:
        page.goto(stack.portal + "/")
        _start_conversation(page, f"集成页码引用 {file['id']}")
        _wait_for_turns(page, 1)
        chip = page.locator(".assistant-body > .md .md-file")
        expect(chip).to_contain_text("第2页")
        chip.click()
        viewer = page.get_by_role("dialog", name=name)
        viewer.wait_for()
        # The printed page the answer pointed at is the one on screen.
        expect(viewer.locator(".pdf-pill")).to_contain_text("第 2 /", timeout=90000)
    finally:
        page.request.delete(stack.portal + f"/api/v1/files/{file['id']}")


def test_a_workspace_page_selection_is_quoted(logged_in, stack):
    """A Work run's own file quotes the page of the render it was shown through."""
    from playwright.sync_api import expect

    page = logged_in
    page.get_by_role("radio", name="工作", exact=True).click()
    _start_conversation(page, "原生工作区 docx", "test-office-vision")
    try:
        # The run writes its own file into the sandbox; its printed render opens while the lease is alive.
        page.get_by_role("button", name=re.compile("^打开预览")).click(timeout=60000)
        pane = page.get_by_role("complementary", name="侧栏")
        scroll = pane.locator(".pdf-scroll").first
        # Case exact: the fixture's other paragraph says "workspace" in lower case.
        span = scroll.locator(".react-pdf__Page__textContent span").filter(has_text=re.compile("Workspace quote")).first
        expect(span).to_be_visible(timeout=90000)
        span.select_text()
        bar = pane.locator(".pdf-selection-bar")
        expect(bar).to_be_visible(timeout=15000)
        bar.get_by_role("button", name="引用").click()
        # The reference names the run's workspace path and the printed page the reader selected.
        chip = page.locator(".composer-box .quote-chip")
        expect(chip).to_be_visible(timeout=15000)
        expect(chip).to_contain_text("Workspace")
        expect(chip).to_contain_text("page:1")
        expect(chip).to_contain_text(".docx")
    finally:
        httpx.post(stack.agent + "/e2e/office-release", timeout=5).raise_for_status()
    _wait_for_turns(page, 1)
