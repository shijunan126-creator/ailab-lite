// @vitest-environment jsdom
// Word, Excel and PowerPoint tabs are server renders now, not a native frame: the element survives a
// revision bump of the same file and is replaced when a different source takes the tab.
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { api } from "../lib/api";

vi.mock("../lib/api", async (original) => ({ ...(await original<typeof import("../lib/api")>()), api: vi.fn() }));
vi.mock("../components/preview/pdf", () => ({ default: () => null }));
vi.mock("../components/preview/file-viewer", () => ({
  PagedPreview: ({ file }: { file: { id: string } }) => <div data-testid="preview">{file.id}</div>,
}));
import PreviewPane from "../components/chat/preview-pane";
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

test("an Office tab renders the server preview, keeps it across a revision and replaces a different file", async () => {
  vi.stubGlobal("React", React);
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: false })));
  vi.mocked(api).mockImplementation(async (url: string) => ({
    id: String(url).split("/").pop(), filename: "draft.docx", size: 10, status: "ready", version: 1, meta: {}, created_at: "", download_url: "",
  }) as never);
  const preview = { filename: "draft.docx", path: "outputs/draft.docx", run_id: "r", version: 0, kind: "native" as const, pages: [] };
  const props = {
    previews: [preview], selected: "draft.docx", onSelect: vi.fn(), onCloseFile: vi.fn(), sources: null, sourcesOn: false,
    onSourcesTab: vi.fn(), onCloseSources: vi.fn(), readers: [], readerUrl: null, readerOn: false, onReaderTab: vi.fn(),
    onCloseReader: vi.fn(), onRead: vi.fn(), onClose: vi.fn(), live: true, downloads: {},
    delivered: { "draft.docx": "f1" }, onReference: vi.fn(), onAsk: vi.fn().mockResolvedValue(undefined),
  };
  const view = render(<PreviewPane {...props} />);
  const node = await screen.findByTestId("preview");
  expect(node.textContent).toBe("f1");
  expect(view.container.querySelector("iframe")).toBeNull();
  view.rerender(<PreviewPane {...props} previews={[{ ...preview, version: 1 }]} />);
  expect(screen.getByTestId("preview")).toBe(node);
  view.rerender(<PreviewPane {...props} previews={[{ ...preview, version: 1 }]} delivered={{ "draft.docx": "f2" }} />);
  await waitFor(() => expect(screen.getByTestId("preview").textContent).toBe("f2"));
});
