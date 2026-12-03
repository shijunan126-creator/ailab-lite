"""A PDF keeps the native frame: real uploads, bounded indices, references and Agent client calls."""

import re
import time

import httpx
import pytest

from .conftest import PLATFORM
from .test_portal import _send, _start_conversation, _wait_for_turns

pytestmark = pytest.mark.e2e
FIXTURES = PLATFORM.parent / "vendor/office-suite/runtime/fixtures"


def _index(page, stack, file_id):
    end = time.monotonic() + 30
    value = None
    while time.monotonic() < end:
        response = page.request.get(f"{stack.portal}/api/v1/files/{file_id}/document")
        assert response.ok, response.text()
        value = response.json()
        assert value.get("status") not in {"failed", "unsupported"}, f"Native document index failed for {file_id}: {value}"
        if value.get("status") == "ready":
            assert value["native"], value
            return value
        page.wait_for_timeout(150)
    raise AssertionError(value)


def _frame(page, name):
    frame = page.frame_locator(f'iframe.office-frame[aria-label="{name}"]')
    end = time.monotonic() + 30
    while not frame.locator(".canvas").is_visible():
        failure = page.locator(".viewer-state").filter(has_text="无法预览")
        assert not failure.count(), f"Native viewer failed for {name}: {failure.all_inner_texts()}"
        assert time.monotonic() < end, f"Native viewer did not open for {name}"
        page.wait_for_timeout(150)
    return frame


def _select(page, frame, kind, question=None):
    """Select real text with the mouse, then add it to the composer, or ask about it right there."""
    from playwright.sync_api import expect

    if kind == "xlsx":
        expect(frame.get_by_role("tab", name="Revenue", exact=True)).to_be_visible(timeout=20000)
        canvas = frame.locator(".xlsx-grid")
        expect(canvas).to_be_visible(timeout=20000)
        box = canvas.bounding_box()
        assert box
        # The first occupied range in the real Revenue worksheet, using actual pointer events.
        page.mouse.move(box["x"] + 80, box["y"] + 45)
        page.mouse.down()
        page.mouse.move(box["x"] + 280, box["y"] + 90, steps=12)
        page.mouse.up()
    else:
        selector = {"docx": "section.office-docx > article p", "pdf": ".textLayer span", "pptx": ".pptx-slide svg text"}[kind]
        text = frame.get_by_text("Product Launch", exact=True).first if kind == "pptx" else frame.locator(selector).first
        expect(text).to_be_visible(timeout=25000)
        if kind == "pdf":
            text.click(click_count=3)
            selection = frame.locator("body").evaluate("() => document.getSelection()?.toString()")
            assert selection and selection.strip(), "real PDF text selection was empty"
        box = text.bounding_box()
        assert box
        if kind != "pdf":
            page.mouse.move(box["x"] + 2, box["y"] + min(box["height"] / 2, 8))
            page.mouse.down()
            page.mouse.move(box["x"] + min(box["width"] - 2, 160), box["y"] + min(box["height"] / 2, 8), steps=12)
            page.mouse.up()
    if question:
        ask = frame.get_by_role("button", name="提问", exact=True)
        expect(ask).to_be_visible(timeout=10000)
        ask.click()
        box = frame.get_by_role("textbox", name="就这里提问…")
        expect(box).to_be_focused()
        box.fill(question)
        box.press("Enter")
        # sent through the outbox as a reference, not left in the composer
        expect(box).to_be_hidden(timeout=10000)
        expect(page.locator(".composer-box .quote-chip")).to_have_count(0)
        return
    add = frame.get_by_role("button", name=re.compile("^添加(到对话)?$"))
    expect(add).to_be_visible(timeout=10000)
    add.click()
    expect(page.locator(".composer-box .quote-chip")).to_be_visible()


@pytest.mark.parametrize("mode", ["对话", "工作"])
@pytest.mark.parametrize("kind,name", [("pdf", "cjk.pdf")])
def test_chat_upload_native_select_quote_send_and_reveal(logged_in, stack, kind, name, mode):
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
    _index(page, stack, file["id"])
    frame = _frame(page, filename)
    _select(page, frame, kind)
    quote = page.locator(".composer-box .quote-chip-text").inner_text()
    assert quote.strip()
    _send(page, "请解释这段引用")
    _wait_for_turns(page, 2)
    sent = page.locator(".turn .quote-chip").last
    expect(sent).to_contain_text(quote)
    if kind == "xlsx":
        frame.get_by_role("tab", name="Notes", exact=True).click()
    sent.click()
    revealed = _frame(page, filename)
    if kind == "xlsx":
        # Switching away before clicking the quote proves that reveal restores its worksheet.
        expect(revealed.get_by_role("tab", name="Revenue", exact=True)).to_have_attribute("aria-selected", "true")
    else:
        end = time.monotonic() + 10
        while not revealed.locator("body").evaluate(
            "() => Boolean(CSS.highlights.get('office-reveal')?.size) || "
            "document.querySelector('.office-revealed, .shape-revealed, .revealed') !== null"
        ):
            assert time.monotonic() < end
            page.wait_for_timeout(100)
    if kind in {"docx", "xlsx", "pptx", "pdf"}:
        results = []
        page.on(
            "response",
            lambda response: results.append(response) if "/client-calls/" in response.url and response.url.endswith("/result") else None,
        )
        _send(page, "原生控制 " + file["id"] + " " + kind)
        _wait_for_turns(page, 3)
        if mode == "对话" and kind in {"pdf", "pptx"}:
            assert results and all(r.ok for r in results)
        else:
            # Work views stay in its sandbox. Word and Excel pages come from the server
            # render, whose page numbers the model already has; browser pagination differs.
            assert not results
        assert "unavailable" not in page.locator(".turn").last.inner_text()
        expect(page.locator(".turn").last).to_contain_text("文档查看结果")
        expect(page.locator(".turn").last).to_contain_text('"input": "image"')
        if mode == "对话":
            expect(page.locator(".turn").last).to_contain_text('"file_id"')


@pytest.mark.parametrize("mode", ["对话", "工作"])
@pytest.mark.parametrize("kind,name", [("pdf", "cjk.pdf")])
def test_native_selection_direct_ask(logged_in, stack, kind, name, mode):
    """Ask in the viewer: the question and its exact reference go out as one message, and the model sees both."""
    from playwright.sync_api import expect

    page = logged_in
    page.get_by_role("radio", name=mode, exact=True).click()
    page.set_input_files(".composer-box input[type=file]", str(FIXTURES / name))
    _start_conversation(page, "原生收件验收", "test-office-vision")
    _wait_for_turns(page, 1)
    chip = page.locator(".turn .attach-chip.open").first
    filename = chip.inner_text().strip()
    chip.click()
    file = next(item for item in page.request.get(stack.portal + "/api/v1/files").json() if item["filename"] == filename)
    _index(page, stack, file["id"])
    frame = _frame(page, filename)
    _select(page, frame, kind, question="就这里直接提问：这段说的是什么？")
    _wait_for_turns(page, 2)
    turn = page.locator(".turn").last
    expect(turn).to_contain_text("就这里直接提问：这段说的是什么？")
    expect(turn.locator(".quote-chip")).to_have_count(1)
    # the scripted model answers with the reference block it received: the file and the selected location
    expect(turn).to_contain_text(f"直接提问引用：{filename} (", timeout=30000)


def test_work_native_unavailable_renders_workspace_only_on_fallback(logged_in, stack):
    from playwright.sync_api import expect

    page = logged_in
    # Force only the browser's admission decision. The workspace snapshot, render,
    # cache and asset delivery still traverse the actual API/Broker/sandbox chain.
    page.route("**/api/v1/runs/*/workspace/document?*", lambda route: route.fulfill(json={"status": "unsupported", "native": False}))
    calls = []
    page.on("response", lambda response: calls.append(response) if "/workspace/preview?" in response.url else None)
    page.get_by_role("radio", name="工作", exact=True).click()
    _start_conversation(page, "原生表格回退验收", "test-office-vision")
    page.get_by_role("button", name=re.compile("^打开预览")).click(timeout=25000)
    try:
        pane = page.get_by_role("complementary", name="侧栏")
        # A workspace workbook now prints like a library one, so its values are in the PDF text layer.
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
        expect(pane.get_by_role("tab", name="fallback.xlsx")).to_be_visible()
    finally:
        httpx.post(stack.agent + "/e2e/office-release", timeout=5).raise_for_status()
    _wait_for_turns(page, 1)
