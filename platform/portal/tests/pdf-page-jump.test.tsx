// @vitest-environment jsdom
// A citation names the printed page of a Word/Excel/PowerPoint file. The preview has to open there: the page is
// what the answer pointed at, and the server render keeps that numbering.
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

vi.mock("react-pdf/dist/Page/TextLayer.css", () => ({}));
vi.mock("react-pdf", async () => {
  const React = await import("react");
  return {
    pdfjs: { GlobalWorkerOptions: {}, version: "5.0.0" },
    Document: ({ file, children, onLoadSuccess }: { file?: string; children?: React.ReactNode; onLoadSuccess?: (value: { numPages: number }) => void }) => {
      const count = typeof file === "string" && file.includes("long.pdf") ? 60 : 3;
      React.useEffect(() => { onLoadSuccess?.({ numPages: count }); }, [count]);
      return React.createElement("div", { className: "react-pdf__Document" }, children);
    },
    Page: ({ pageNumber }: { pageNumber: number }) =>
      React.createElement("div", { className: "react-pdf__Page", "data-rendered-page": String(pageNumber) }),
  };
});

import PdfDocument from "../components/preview/pdf-document";

// jsdom has neither: the page measures its width and reads which page is on screen when a browser has them.
vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

test("a citation opens the printed page it names", async () => {
  const seen: string[] = [];
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    seen.push(this.getAttribute("data-page-number") || "");
  } as typeof Element.prototype.scrollIntoView;

  render(<PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" initialPage={3} />);

  await waitFor(() => expect(seen).toContain("3"));
  expect(screen.getByText("第 3 / 3 页")).toBeTruthy();
});

test("without a citation the document opens at its first page", async () => {
  const seen: string[] = [];
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    seen.push(this.getAttribute("data-page-number") || "");
  } as typeof Element.prototype.scrollIntoView;

  render(<PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" />);

  await waitFor(() => expect(screen.getByText("第 1 / 3 页")).toBeTruthy());
  expect(seen).toEqual([]);
});

test("a reveal scrolls to the page the model pointed at, every time it points again", async () => {
  const seen: string[] = [];
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    seen.push(this.getAttribute("data-page-number") || "");
  } as typeof Element.prototype.scrollIntoView;

  const { rerender } = render(
    <PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" reveal={{ seq: 1, targets: [{ at: "page:2" }] }} />,
  );
  await waitFor(() => expect(seen).toContain("2"));

  rerender(<PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" reveal={{ seq: 2, targets: [{ at: "page:3" }] }} />);
  await waitFor(() => expect(seen).toContain("3"));
  expect(screen.getByText("第 3 / 3 页")).toBeTruthy();
});

test("long documents mount only nearby pages and still jump to page 50", async () => {
  const seen: string[] = [];
  Element.prototype.scrollIntoView = function scrollIntoView(this: Element) {
    seen.push(this.getAttribute("data-page-number") || "");
  } as typeof Element.prototype.scrollIntoView;

  const { container, rerender } = render(<PdfDocument url="/v1/files/long.pdf" title="长文档.pdf" />);
  await waitFor(() => expect(screen.getByText("第 1 / 60 页")).toBeTruthy());
  expect(container.querySelectorAll(".pdf-page")).toHaveLength(60);
  // Only pages within the window around page 1 (1..4) mount a PDF.js Page.
  expect(container.querySelectorAll(".react-pdf__Page")).toHaveLength(4);
  expect(container.querySelector('[data-rendered-page="50"]')).toBeNull();

  rerender(<PdfDocument url="/v1/files/long.pdf" title="长文档.pdf" reveal={{ seq: 1, targets: [{ at: "page:50" }] }} />);
  await waitFor(() => expect(seen).toContain("50"));
  expect(screen.getByText("第 50 / 60 页")).toBeTruthy();
  expect(container.querySelector('[data-rendered-page="50"]')).not.toBeNull();
  expect(container.querySelector('[data-rendered-page="1"]')).toBeNull();
});

test("parent re-renders with a new onView callback do not re-fire onView, and unmount clears search highlight", async () => {
  const highlights = new Map<string, unknown>([
    ["ailab-reveal", {}],
    ["ailab-search", {}],
  ]);
  vi.stubGlobal("CSS", { highlights });

  const calls: string[] = [];
  const { rerender, unmount } = render(
    <PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" onView={(at) => calls.push(at)} />,
  );
  await waitFor(() => expect(calls).toEqual(["page:1"]));

  rerender(<PdfDocument url="/v1/files/f1/document.pdf" title="报告.docx" onView={(at) => calls.push(at)} />);
  expect(calls).toEqual(["page:1"]);

  unmount();
  expect(highlights.has("ailab-reveal")).toBe(false);
  expect(highlights.has("ailab-search")).toBe(false);
});
