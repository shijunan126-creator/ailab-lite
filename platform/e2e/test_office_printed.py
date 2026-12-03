"""The printed PDF page is the only PDF preview: selection, references, capture and workspace renders."""

import re
import time

import httpx
import pytest

from .conftest import PLATFORM
from .test_office_pages import _last_turn, _open_attachment, _paged
from .test_portal import _send, _start_conversation, _wait_for_turns

pytestmark = pytest.mark.e2e
FIXTURES = PLATFORM.parent / "vendor/office-suite/runtime/fixtures"


def _printed(page, name):
    """The printed pages of one file in the pane: what the opt-in acceptance suite waits on for "the viewer is in"."""
    return page.get_by_role("complementary", name="侧栏").locator(f'.pdf-scroll[aria-label="{name}"] canvas').first


def _select(pane):
    """Select real text on the printed page; the actions come from that selection. No needle: the fixture is a
    CJK sample whose runs the text layer may split, so the first run of readable text is the one selected."""
    from playwright.sync_api import expect

    span = pane.locator(".react-pdf__Page__textContent span").filter(has_text=re.compile(r"\S{2,}")).first
    expect(span).to_be_visible(timeout=90000)
    span.select_text()
    bar = pane.locator(".pdf-selection-bar")
    expect(bar).to_be_visible(timeout=15000)
    return bar


def _highlighted(page):
    """The words a reveal quotes, marked in the printed page by lib/pdf-highlight.ts."""
    end = time.monotonic() + 15
    while not page.evaluate("() => Boolean(CSS.highlights.get('ailab-reveal')?.size)"):
        assert time.monotonic() < end, "the revealed quote was not marked on the printed page"
        page.wait_for_timeout(100)


@pytest.mark.parametrize("mode", ["对话", "工作"])
@pytest.mark.parametrize("kind,name", [("pdf", "cjk.pdf")])
def test_chat_upload_printed_select_quote_send_and_reveal(logged_in, stack, kind, name, mode):
    from playwright.sync_api import expect

    page = logged_in
    page.get_by_role("radio", name=mode, exact=True).click()
    page.set_input_files(".composer-box input[type=file]", str(FIXTURES / name))
    _start_conversation(page, "原生收件验收", "test-office-vision")
    _wait_for_turns(page, 1)
    chip = page.locator(".turn .attach-chip.open").first
    filename = chip.inner_text().strip()
    chip.click()
    source = page.request.get(stack.portal + "/api/v1/files").json()
    file = next(item for item in source if item["filename"] == filename)
    bar = _select(_paged(page, stack, filename))
    bar.get_by_role("button", name="引用").click()
    expect(page.locator(".composer-box .quote-chip")).to_be_visible(timeout=15000)
    quote = page.locator(".composer-box .quote-chip-text").inner_text()
    assert quote.strip()
    _send(page, "请解释这段引用")
    _wait_for_turns(page, 2)
    sent = page.locator(".turn .quote-chip").last
    expect(sent).to_contain_text(quote.strip())
    # The message carries the quote, and its reference names the printed page the text was read on.
    refs = _last_turn(page, stack)["doc_refs"]
    assert len(refs) == 1, refs
    assert refs[0]["at"] == "page:1", refs
    assert " ".join(quote.split()) in " ".join(refs[0]["quote"].split()), refs
    # Clicking the sent chip brings that page back and marks the words it quoted.
    sent.click()
    expect(page.get_by_role("complementary", name="侧栏").locator(f'.pdf-scroll[aria-label="{filename}"]').first).to_be_visible(timeout=30000)
    _highlighted(page)
    results = []
    page.on(
        "response",
        lambda response: results.append(response) if "/client-calls/" in response.url and response.url.endswith("/result") else None,
    )
    _send(page, "原生控制 " + file["id"] + " " + kind)
    _wait_for_turns(page, 3)
    turn = page.locator(".turn").last
    if mode == "对话":
        # The printed pane answers the model's capture_view: the image of the page reaches the tool call.
        assert results and all(r.ok for r in results)
        expect(turn).to_contain_text("文档查看结果")
        expect(turn).to_contain_text('"input": "image"')
        expect(turn).to_contain_text('"file_id"')
    else:
        # Work views stay in its sandbox: the browser is never asked for the page.
        assert not results
    assert "unavailable" not in turn.inner_text()


@pytest.mark.parametrize("mode", ["对话", "工作"])
@pytest.mark.parametrize("kind,name", [("pdf", "cjk.pdf")])
def test_printed_selection_direct_ask(logged_in, stack, kind, name, mode):
    """Ask in the pane: the question and its exact reference go out as one message, and the model sees both."""
    from playwright.sync_api import expect

    page = logged_in
    page.get_by_role("radio", name=mode, exact=True).click()
    page.set_input_files(".composer-box input[type=file]", str(FIXTURES / name))
    _start_conversation(page, "原生收件验收", "test-office-vision")
    _wait_for_turns(page, 1)
    chip = page.locator(".turn .attach-chip.open").first
    filename = chip.inner_text().strip()
    chip.click()
    bar = _select(_paged(page, stack, filename))
    bar.get_by_role("textbox", name="就所选内容提问").fill("就这里直接提问：这段说的是什么？")
    bar.get_by_role("button", name="提问", exact=True).click()
    expect(bar).to_be_hidden(timeout=15000)
    # the question left from the viewer, not from a composer holding a quote
    expect(page.locator(".composer-box .quote-chip")).to_have_count(0)
    _wait_for_turns(page, 2)
    turn = page.locator(".turn").last
    expect(turn).to_contain_text("就这里直接提问：这段说的是什么？")
    expect(turn.locator(".quote-chip")).to_have_count(1)
    sent = _last_turn(page, stack)
    assert len(sent["doc_refs"]) == 1, sent["doc_refs"]
    assert sent["doc_refs"][0]["at"] == "page:1", sent["doc_refs"]
    # the scripted model answers with the reference block it received: the file and the selected location
    expect(turn).to_contain_text(f"直接提问引用：{filename} (", timeout=30000)


def test_work_printed_preview_renders_the_workspace(logged_in, stack):
    from playwright.sync_api import expect

    page = logged_in
    # The workspace snapshot, render, cache and asset delivery all traverse the actual API/Broker/sandbox chain.
    calls = []
    page.on("response", lambda response: calls.append(response) if "/workspace/preview?" in response.url else None)
    page.get_by_role("radio", name="工作", exact=True).click()
    _start_conversation(page, "原生表格回退验收", "test-office-vision")
    page.get_by_role("button", name=re.compile("^打开预览")).click(timeout=25000)
    try:
        pane = page.get_by_role("complementary", name="侧栏")
        # A workspace workbook prints like a library one, so its values are in the PDF text layer.
        expect(pane.locator(".pdf-scroll").first).to_contain_text("华东", timeout=90000)
        assert len(calls) == 1 and calls[0].ok
        first = calls[0].json()
        assert first["kind"] == "pages", first
        assert first["pdf"].endswith("document.pdf"), first
        assert "华东" in "".join(first.get("pages_text") or []), first
        # A second explicit request takes a fresh source snapshot but reuses the
        # same immutable server assets, instead of exporting the workbook again.
        cached = page.request.get(calls[0].url)
        assert cached.ok and cached.json() == first
    finally:
        httpx.post(stack.agent + "/e2e/office-release", timeout=5).raise_for_status()
    _wait_for_turns(page, 1)
