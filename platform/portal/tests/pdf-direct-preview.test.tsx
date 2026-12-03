// @vitest-environment jsdom
// A PDF is its own printed document: the pane opens the file with PDF.js, not the page images the renderer made
// of it, so a PDF keeps the text layer, search and zoom every other format gets from the server render.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

vi.mock("../lib/api", async (original) => ({ ...(await original<typeof import("../lib/api")>()), api: vi.fn() }));
vi.mock("../components/preview/pdf", () => ({ default: ({ url }: { url: string }) => <div data-testid="printed">{url}</div> }));
vi.mock("../components/preview/pages", () => ({ default: () => <div data-testid="images" /> }));
import { PagedPreview } from "../components/preview/file-viewer";

const file = {
  id: "f1",
  filename: "report.pdf",
  size: 1024,
  status: "ready",
  version: 1,
  meta: {},
  created_at: "",
  download_url: "/v1/files/f1/content",
  content_type: "application/pdf",
  preview: { status: "ready", kind: "pages", pages: ["p-1.png"] },
} as never;

afterEach(cleanup);

test("a PDF opens as the file itself, not as the page images a render made of it", () => {
  render(<PagedPreview file={file} />);
  expect(screen.getByTestId("printed").textContent).toContain("/v1/files/f1/content");
  expect(screen.queryByTestId("images")).toBeNull();
});

test("a printed PDF from the renderer is preferred for the formats that have one", () => {
  const docx = { ...(file as object), filename: "report.docx", download_url: "/v1/files/f1/content", preview: { status: "ready", kind: "pages", pages: ["p-1.png"], pdf: "document.pdf" } } as never;
  render(<PagedPreview file={docx} />);
  expect(screen.getByTestId("printed").textContent).toContain("document.pdf");
});
