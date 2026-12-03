"use client";

import { useEffect, useRef, useState } from "react";
import { Document, Page, pdfjs } from "react-pdf";
import "react-pdf/dist/Page/TextLayer.css";
import DocLoading from "./doc-loading";

pdfjs.GlobalWorkerOptions.workerSrc = new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url).toString();

// Module-level constant: react-pdf tears down and re-fetches the whole document whenever the options
// identity changes, and an inline literal would reload the PDF on every chat stream event.
// isEvalSupported: the Portal CSP forbids eval, and PDF.js would otherwise probe it (a logged violation per file).
// The data URLs point at app/pdfjs, which serves the files of the same PDF.js version.
const ASSETS = `/pdfjs/${pdfjs.version}`;
const PDF_OPTIONS = {
  withCredentials: true,
  isEvalSupported: false,
  cMapUrl: `${ASSETS}/cmaps/`,
  standardFontDataUrl: `${ASSETS}/standard_fonts/`,
  wasmUrl: `${ASSETS}/wasm/`,
  iccUrl: `${ASSETS}/iccs/`,
};

/** A run of text the user selected in the text layer: the page it sits on, and the text itself. */
export type PdfSelection = { at: string; text: string };

/** PDF.js preview: selectable text, zoom, lazy-ish page rendering; the backend only has to produce the PDF.
 * `onSelect` reports the text-layer selection so callers can offer quoting it, like the native viewer does. */
export default function PdfDocument({ url, title, onSelect, children }: {
  url: string;
  title: string;
  onSelect?: (selection: PdfSelection | null) => void;
  /** Floats over the pages with the caller's own controls (the selection actions). */
  children?: React.ReactNode;
}) {
  const [pages, setPages] = useState(0);
  const [zoom, setZoom] = useState(1);
  const [width, setWidth] = useState(720);
  const [error, setError] = useState("");
  const box = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const element = box.current;
    if (!element) return;
    const measure = () => setWidth(Math.max(280, element.clientWidth - 32));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // The text layer is ordinary DOM, so a selection is read the same way as in any page. react-pdf marks each
  // page wrapper with data-page-number, which is what turns pixels into a citable "page:N".
  useEffect(() => {
    if (!onSelect) return;
    const element = box.current;
    if (!element) return;
    const read = () => {
      const selection = window.getSelection();
      const text = (selection?.toString() || "").trim();
      if (!selection || !text || selection.rangeCount === 0) return onSelect(null);
      const anchor = selection.getRangeAt(0).startContainer;
      const node = anchor.nodeType === Node.ELEMENT_NODE ? (anchor as Element) : anchor.parentElement;
      if (!node || !element.contains(node)) return onSelect(null);
      // react-pdf marks the page wrapper itself in some versions and only the class in others: read the
      // attribute when it is there, otherwise count the rendered pages.
      const pageNode = node.closest("[data-page-number], .pdf-page");
      if (!pageNode) return onSelect(null);
      const marked = pageNode.getAttribute("data-page-number");
      const page = marked ? Number(marked) : Array.from(element.querySelectorAll(".pdf-page")).indexOf(pageNode) + 1;
      if (!page) return onSelect(null);
      onSelect({ at: `page:${page}`, text: text.slice(0, 4000) });
    };
    const clear = (event: Event) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest?.(".pdf-selection-bar")) return; // the bar's own buttons keep the selection
      queueMicrotask(() => (window.getSelection()?.isCollapsed ? onSelect(null) : undefined));
    };
    element.addEventListener("mouseup", read);
    element.addEventListener("touchend", read);
    element.addEventListener("mousedown", clear);
    return () => {
      element.removeEventListener("mouseup", read);
      element.removeEventListener("touchend", read);
      element.removeEventListener("mousedown", clear);
    };
  }, [onSelect]);

  const shown = Math.min(pages, 40);
  return (
    <div className="pdf-preview">
      <div className="pdf-scroll" ref={box} aria-label={title}>
        {error ? <div className="alert error">{error}</div> : null}
        {/* suspense={false}: keep the inline loading spinner and error message; react-pdf 11 otherwise throws into an Error Boundary. */}
        <Document
          file={url}
          options={PDF_OPTIONS}
          suspense={false}
          onLoadSuccess={({ numPages }) => {
            setPages(numPages);
            setError("");
          }}
          onLoadError={(reason) => setError(`PDF 加载失败：${reason?.message || reason}`)}
          loading={<DocLoading shape="page" />}
        >
          {Array.from({ length: shown }, (_, index) => (
            <Page
              key={index + 1}
              pageNumber={index + 1}
              width={width * zoom}
              renderTextLayer
              renderAnnotationLayer={false}
              loading=""
              className="pdf-page"
              devicePixelRatio={typeof window === "undefined" ? 1 : Math.min(2, window.devicePixelRatio || 1)}
            />
          ))}
        </Document>
        {pages > shown ? <div className="hint" style={{ padding: 12 }}>只显示前 {shown} 页，共 {pages} 页。</div> : null}
      </div>
      {children}
      {/* Floats over the pages, like the native viewer's page control: the pane's title bar is the only bar. */}
      {pages ? (
        <div className="pdf-pill">
          <span>{pages} 页</span>
          <button type="button" onClick={() => setZoom((value) => Math.max(0.6, Math.round((value - 0.1) * 10) / 10))} aria-label="缩小" disabled={zoom <= 0.6}>
            −
          </button>
          <span className="pdf-zoom">{Math.round(zoom * 100)}%</span>
          <button type="button" onClick={() => setZoom((value) => Math.min(2, Math.round((value + 0.1) * 10) / 10))} aria-label="放大" disabled={zoom >= 2}>
            +
          </button>
        </div>
      ) : null}
    </div>
  );
}
