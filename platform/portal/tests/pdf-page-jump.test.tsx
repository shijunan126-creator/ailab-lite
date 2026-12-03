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
    Document: ({ children, onLoadSuccess }: { children?: React.ReactNode; onLoadSuccess?: (value: { numPages: number }) => void }) => {
      React.useEffect(() => { onLoadSuccess?.({ numPages: 3 }); }, [onLoadSuccess]);
      return React.createElement("div", { className: "react-pdf__Document" }, children);
    },
    Page: ({ pageNumber }: { pageNumber: number }) =>
      React.createElement("div", { className: "pdf-page", "data-page-number": String(pageNumber) }),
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
