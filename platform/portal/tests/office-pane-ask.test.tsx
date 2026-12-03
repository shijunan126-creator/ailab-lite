// @vitest-environment jsdom
// A question asked in the native viewer, through the real side pane: PreviewPane picks the document's identity
// (library file, delivered file or Work workspace path), OfficeView freezes it with the version the user saw,
// and the pane's onAsk (Chat's outbox submit with docRefs) gets exactly that.
//
// Word, Excel and PowerPoint no longer open a native viewer: the pane shows the server's printed pages, which
// carry no selection protocol, so asking from a selection stays a PDF-only capability.
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import PreviewPane, { type PanePreview } from "../components/chat/preview-pane";
import { api } from "../lib/api";
import { frameBridge } from "./office-bridge";

vi.mock("../lib/api", async (original) => ({ ...(await original<typeof import("../lib/api")>()), api: vi.fn() }));
vi.mock("../components/preview/pdf", () => ({ default: () => null }));
vi.mock("../components/preview/file-viewer", () => ({ PagedPreview: () => <div data-testid="server-preview" /> }));
const request = vi.mocked(api);

beforeEach(() => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false })));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => (String(url).endsWith("manifest.json") ? { ok: true, json: async () => ({ version: "v" }) } : { ok: true, text: async () => "asset" })));
  request.mockReset().mockImplementation(async (url: string) => {
    const path = String(url);
    // LibraryPane reads the file row first; every other call is the render it asks for.
    if (path.endsWith("/document")) return { status: "ready", native: true, version: `sha-${path}`, bytes: 10 };
    if (/^\/v1\/files\/[^/]+$/.test(path)) {
      return { id: path.split("/").pop(), filename: "季度.docx", size: 10, status: "ready", version: 1, meta: {}, created_at: "", download_url: "" };
    }
    return { status: "pending", kind: "pages", native: true, version: `sha-${path}`, bytes: 10 };
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const OFFICE = ["docx", "xlsx", "pptx"] as const;
const SOURCES = ["library", "delivered", "workspace"] as const;

function pane(kind: string, source: (typeof SOURCES)[number], onAsk: (question: string, ref: unknown, label: string) => Promise<void>) {
  const filename = `季度.${kind}`;
  const preview: PanePreview =
    source === "library"
      ? { filename, libraryFileId: "lib1", version: 0, kind: "pages", pages: [] } as unknown as PanePreview
      : { filename, run_id: "run1", path: `/workspace/outputs/${filename}`, version: 0, kind: "native", pages: [] } as unknown as PanePreview;
  const key = source === "library" ? "file:lib1" : filename;
  render(
    <PreviewPane
      previews={[preview]} selected={key} onSelect={vi.fn()} onCloseFile={vi.fn()} sources={null} sourcesOn={false}
      onSourcesTab={vi.fn()} onCloseSources={vi.fn()} readers={[]} readerUrl={null} readerOn={false} onReaderTab={vi.fn()}
      onCloseReader={vi.fn()} onRead={vi.fn()} onClose={vi.fn()} live={false} downloads={{}} conversationId="c1"
      delivered={source === "delivered" ? { [filename]: "delivered1" } : {}} onReference={vi.fn()} onAsk={onAsk}
    />,
  );
  return filename;
}

const asked = (part: string) => request.mock.calls.map(([url]) => String(url)).filter((url) => url.includes(part));

for (const kind of OFFICE)
  for (const source of SOURCES)
    test(`${kind} ${source}: shows the server render and offers no selection actions`, async () => {
      const onAsk = vi.fn().mockResolvedValue(undefined);
      pane(kind, source, onAsk);
      const fileId = source === "library" ? "lib1" : "delivered1";
      if (source === "workspace") {
        await waitFor(() => expect(asked("/v1/runs/run1/workspace/preview?path=")).toHaveLength(1));
      } else {
        // The pane reads the file row and hands it to the shared server preview component.
        await waitFor(() => expect(asked(`/v1/files/${fileId}`).length).toBeGreaterThan(0));
        expect(await screen.findByTestId("server-preview")).toBeTruthy();
      }
      expect(onAsk).not.toHaveBeenCalled();
      expect(document.querySelector("iframe")).toBeNull();
    });

// PDF keeps the native viewer, so the selection protocol still carries a question with the exact version.
test("pdf library: asking about a selection sends it with the exact document version", async () => {
  const onAsk = vi.fn().mockResolvedValue(undefined);
  const filename = pane("pdf", "library", onAsk);
  const b = await frameBridge(filename);
  await b.send({ t: "ready", viewId: "pdf-library" });
  const path = `库/${filename}`;
  await b.send({ t: "ask", id: 7, question: "这里的数字怎么来的？", reference: { path, at: "page:1", text: "所选内容" } });
  expect(onAsk).toHaveBeenCalledWith("这里的数字怎么来的？", { file_id: "lib1", version: "sha-/v1/files/lib1/document", at: "page:1", quote: "所选内容" }, `${filename} · page:1`);
  expect(b.reply(7)).toMatchObject({ ok: true });
});

test("a question that could not be sent tells the viewer, which keeps the selection for another try", async () => {
  const onAsk = vi.fn().mockRejectedValue(new Error("额度已用完"));
  const filename = pane("pdf", "library", onAsk);
  const b = await frameBridge(filename);
  await b.send({ t: "ready", viewId: "failing" });
  await b.send({ t: "ask", id: 1, question: "解释", reference: { path: `库/${filename}`, at: "page:1", text: "句子" } });
  expect(b.reply(1)).toMatchObject({ ok: false, error: { message: "额度已用完" } });
});

test("a question about another document than the one shown is refused, not sent", async () => {
  const onAsk = vi.fn().mockResolvedValue(undefined);
  const filename = pane("pdf", "library", onAsk);
  const b = await frameBridge(filename);
  await b.send({ t: "ask", id: 1, question: "解释", reference: { path: "库/别的.pdf", at: "page:1", text: "1" } });
  expect(onAsk).not.toHaveBeenCalled();
  expect(b.reply(1)).toMatchObject({ ok: false });
});
