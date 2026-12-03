"use client";

import { useEffect, useRef, useState } from "react";
import { Document, Page, pdfjs } from "react-pdf";
import "react-pdf/dist/Page/TextLayer.css";
import DocLoading from "./doc-loading";
import { capturePdfPage, type CapturePage } from "../../lib/pdf-capture";
import { REVEAL_HIGHLIGHT, SEARCH_HIGHLIGHT, clearHighlight, markQuote } from "../../lib/pdf-highlight";
import { outlineOf, type OutlineEntry, type OutlineSource } from "../../lib/pdf-outline";
import { searchDocument, type PdfHit, type SearchablePdf } from "../../lib/pdf-search";
import PdfThumb, { type ThumbSource } from "./pdf-thumb";
import { IconPages, IconSearch } from "../icons";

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

/** The model pointing at places in this document (a citation the reader clicked): `page:N` of the printed render. */
export type PdfReveal = { seq: number; targets: { at: string; quote?: string }[] };

/** The page a selection starts on: react-pdf marks the wrapper with data-page-number, older builds only
 * the class, so fall back to counting the rendered pages. */
export function selectionOf(element: HTMLElement, selection: Selection | null): PdfSelection | null {
  const text = (selection?.toString() || "").trim();
  if (!selection || !text || selection.rangeCount === 0) return null;
  const anchor = selection.getRangeAt(0).startContainer;
  const node = anchor.nodeType === Node.ELEMENT_NODE ? (anchor as Element) : anchor.parentElement;
  if (!node || !element.contains(node)) return null;
  const pageNode = node.closest("[data-page-number], .pdf-page");
  if (!pageNode) return null;
  const marked = pageNode.getAttribute("data-page-number");
  const page = marked ? Number(marked) : Array.from(element.querySelectorAll(".pdf-page")).indexOf(pageNode) + 1;
  if (!page) return null;
  return { at: `page:${page}`, text: text.slice(0, 4000) };
}

/** PDF.js preview: selectable text, zoom, lazy-ish page rendering; the backend only has to produce the PDF.
 * `onSelect` reports the text-layer selection so callers can offer quoting it, like the native viewer does. */
export default function PdfDocument({ url, title, initialPage, reveal, onSelect, onView, onCapture, children }: {
  url: string;
  title: string;
  /** The printed page a citation named: the document opens there instead of at its start. */
  initialPage?: number;
  /** A newer sequence scrolls the document to the page the model pointed at. */
  reveal?: PdfReveal | null;
  /** Reports where the reader is: the page on screen, and the run of text they last selected. */
  onView?: (at: string, selection: PdfSelection | null) => void;
  /** Hands the caller a way to photograph a page: capture_view reaches it through the view id. */
  onCapture?: (capture: CapturePage) => void;
  onSelect?: (selection: PdfSelection | null) => void;
  /** Floats over the pages with the caller's own controls (the selection actions). */
  children?: React.ReactNode;
}) {
  const [pages, setPages] = useState(0);
  const [current, setCurrent] = useState(1);
  const [zoom, setZoom] = useState(1);
  const [width, setWidth] = useState(720);
  const [error, setError] = useState("");
  // A browser search: the words, the pages that hold them, and which of those is on screen.
  const [find, setFind] = useState(false);
  const [term, setTerm] = useState("");
  const [hits, setHits] = useState<PdfHit[]>([]);
  const [hitAt, setHitAt] = useState(0);
  const [searching, setSearching] = useState(false);
  // The page list and the document's own bookmarks, both drawn from the document already open.
  const [drawer, setDrawer] = useState<"pages" | "outline" | null>(null);
  const [outline, setOutline] = useState<OutlineEntry[] | null>(null);
  const loaded = useRef<SearchablePdf | null>(null);
  const box = useRef<HTMLDivElement | null>(null);
  // A page the reader was sent to stays the page on screen until the scroll settles: the observer that
  // follows the reader would otherwise report the old page back while the jump is still animating.
  const pinned = useRef(0);

  useEffect(() => {
    const element = box.current;
    if (!element) return;
    const measure = () => setWidth(Math.max(280, element.clientWidth - 32));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // The model asks the pane, not the file: the shutter reads whichever page is on screen now.
  useEffect(() => {
    if (onCapture) onCapture((at, maxWidth) => capturePdfPage(box.current, at, maxWidth));
  }, [onCapture]);

  // The text layer is ordinary DOM, so a selection is read the same way as in any page. `selectionchange`
  // is the only event that covers every way of selecting - drag, double click, Shift+arrows, touch - where
  // a mouseup listener would miss the keyboard entirely.
  useEffect(() => {
    if (!onSelect) return;
    const element = box.current;
    if (!element) return;
    let timer = 0;
    const read = () => {
      // Clicking the actions' own buttons and input must not throw the selection away.
      if (document.activeElement?.closest?.(".pdf-selection-bar")) return;
      onSelect(selectionOf(element, window.getSelection()));
    };
    // selectionchange fires on every step of a drag; settle before rendering the actions.
    const changed = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(read, 120);
    };
    document.addEventListener("selectionchange", changed);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("selectionchange", changed);
    };
  }, [onSelect]);

  // A citation names the printed page, so open there. A zoom or a scroll afterwards must not pull the reader
  // back: one document is jumped in once, however often this re-renders.
  const jumped = useRef<string | null>(null);
  useEffect(() => {
    if (!initialPage || initialPage < 2 || !pages) return;
    const key = `${url}#${initialPage}`;
    if (jumped.current === key) return;
    // The page wrapper exists as soon as the count is known; its canvas fills in a frame later, so wait one.
    const frame = requestAnimationFrame(() => {
      const element = box.current?.querySelector<HTMLElement>(`.pdf-page[data-page-number="${initialPage}"]`);
      if (!element) return;
      jumped.current = key;
      pinned.current = Date.now() + 800;
      element.scrollIntoView({ block: "start" });
      setCurrent(initialPage);
    });
    return () => cancelAnimationFrame(frame);
  }, [initialPage, pages, url]);

  // A reveal is repeated for every new sequence: quoting the same page again must bring it back.
  const revealed = useRef(0);
  useEffect(() => {
    if (!reveal || reveal.seq <= revealed.current || !pages) return;
    const named = reveal.targets.find((target) => {
      const page = Number(target.at.replace(/^(?:page|slide):/, ""));
      return Number.isInteger(page) && page >= 1 && page <= pages;
    });
    const target = named ? Number(named.at.replace(/^(?:page|slide):/, "")) : 0;
    if (!target) return;
    revealed.current = reveal.seq;
    clearHighlight(REVEAL_HIGHLIGHT);
    const frame = requestAnimationFrame(() => {
      const element = box.current?.querySelector<HTMLElement>(`.pdf-page[data-page-number="${target}"]`);
      pinned.current = Date.now() + 800;
      if (element) element.scrollIntoView({ block: "start" });
      setCurrent(target);
    });
    // The text of a page is drawn a frame or two after its wrapper, so the quote is looked for a few times
    // and then left alone: a page that never renders simply ends up without the mark.
    const quote = named?.quote;
    let tries = 0;
    const timer = quote
      ? setInterval(() => {
          const page = box.current?.querySelector<HTMLElement>(`.pdf-page[data-page-number="${target}"]`);
          if (page && markQuote(page, quote)) clearInterval(timer);
          else if (++tries >= 8) clearInterval(timer);
        }, 150)
      : undefined;
    return () => {
      cancelAnimationFrame(frame);
      if (timer) clearInterval(timer);
    };
  }, [reveal, pages]);

  // The mark belongs to the page that was open, not to the next document this pane shows.
  useEffect(() => () => clearHighlight(), []);

  // Where the reader is, for the model: the page on screen and the text they last selected.
  const picked = useRef<PdfSelection | null>(null);
  useEffect(() => {
    if (onView && current) onView(`page:${current}`, picked.current);
  }, [current, onView]);
  useEffect(() => {
    if (!onSelect) return;
    const element = box.current;
    if (!element) return;
    const watch = () => {
      picked.current = selectionOf(element, window.getSelection());
      if (onView && current) onView(`page:${current}`, picked.current);
    };
    document.addEventListener("selectionchange", watch);
    return () => document.removeEventListener("selectionchange", watch);
  }, [onSelect, onView, current]);

  // A search asks every page for its text; a newer term abandons the older walk instead of joining it.
  useEffect(() => {
    setHits([]);
    setHitAt(0);
    const pdf = loaded.current;
    if (!find || !term.trim() || !pdf) return;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setSearching(true);
      searchDocument(pdf, term, controller.signal)
        .then((found) => {
          if (controller.signal.aborted) return;
          setHits(found);
          setHitAt(0);
          if (found.length) jumpTo(found[0].page, term);
        })
        .catch(() => undefined)
        .finally(() => {
          if (!controller.signal.aborted) setSearching(false);
        });
    }, 250);
    return () => {
      controller.abort();
      clearTimeout(timer);
      setSearching(false);
    };
    // The walk itself is not a dependency: only a new term or the document being opened starts one.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [find, term]);

  // The bookmarks are read the first time the navigation is opened, not for every document that is shown.
  useEffect(() => {
    const pdf = loaded.current;
    if (drawer !== "outline" || outline || !pdf) return;
    let stale = false;
    void outlineOf(pdf as unknown as OutlineSource)
      .then((entries) => !stale && setOutline(entries))
      .catch(() => !stale && setOutline([]));
    return () => {
      stale = true;
    };
  }, [drawer, outline]);

  // Which page is on screen, for the page control: the same reading as the image pages use.
  useEffect(() => {
    const root = box.current;
    if (!root || !pages || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      if (Date.now() < pinned.current) return;
      const middle = root.getBoundingClientRect().top + root.clientHeight * 0.15;
      const visible = entries.filter((e) => e.isIntersecting).sort((a, b) => {
        const distance = (e: IntersectionObserverEntry) => Math.abs(e.boundingClientRect.top + e.boundingClientRect.height / 2 - middle);
        return distance(a) - distance(b);
      });
      if (visible.length) setCurrent(Number((visible[0].target as HTMLElement).dataset.pageNumber) || 1);
    }, { root, rootMargin: "-10% 0px -80% 0px" });
    root.querySelectorAll(".pdf-page").forEach((element) => observer.observe(element));
    return () => observer.disconnect();
  }, [pages]);

  /** Shows a page and marks the words that were looked for on it, the way a reveal marks a quote. */
  function jumpTo(page: number, quote?: string) {
    pinned.current = Date.now() + 800;
    setCurrent(page);
    clearHighlight(SEARCH_HIGHLIGHT);
    requestAnimationFrame(() => {
      const element = box.current?.querySelector<HTMLElement>(`.pdf-page[data-page-number="${page}"]`);
      if (element) element.scrollIntoView({ block: "start" });
    });
    if (!quote) return;
    let tries = 0;
    const timer = setInterval(() => {
      const element = box.current?.querySelector<HTMLElement>(`.pdf-page[data-page-number="${page}"]`);
      if (element && markQuote(element, quote, SEARCH_HIGHLIGHT)) clearInterval(timer);
      else if (++tries >= 8) clearInterval(timer);
    }, 150);
  }

  function step(by: number) {
    if (!hits.length) return;
    const next = (hitAt + by + hits.length) % hits.length;
    setHitAt(next);
    jumpTo(hits[next].page, term);
  }

  const shown = Math.min(pages, 40);
  return (
    <div className="pdf-preview">
      {find ? (
        <div className="pdf-find" role="search">
          <IconSearch size={14} />
          <input
            value={term}
            autoFocus
            onChange={(event) => setTerm(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") step(event.shiftKey ? -1 : 1);
              if (event.key === "Escape") setFind(false);
            }}
            placeholder="在文档中查找"
            aria-label="在文档中查找"
          />
          <span className="pdf-find-count" aria-live="polite">
            {searching ? "…" : term.trim() ? (hits.length ? `${hitAt + 1} / ${hits.length}` : "无结果") : ""}
          </span>
          <button type="button" onClick={() => step(-1)} disabled={!hits.length} aria-label="上一个结果">
            ↑
          </button>
          <button type="button" onClick={() => step(1)} disabled={!hits.length} aria-label="下一个结果">
            ↓
          </button>
          <button
            type="button"
            onClick={() => {
              setFind(false);
              setTerm("");
              clearHighlight(SEARCH_HIGHLIGHT);
            }}
            aria-label="关闭查找"
          >
            ×
          </button>
        </div>
      ) : null}
      {drawer ? (
        <div className="pdf-drawer" aria-label="文档导航">
          <div className="pdf-drawer-tabs" role="tablist">
            <button type="button" role="tab" aria-selected={drawer === "pages"} onClick={() => setDrawer("pages")}>
              缩略图
            </button>
            <button type="button" role="tab" aria-selected={drawer === "outline"} onClick={() => setDrawer("outline")}>
              目录
            </button>
            <button type="button" className="pdf-drawer-close" onClick={() => setDrawer(null)} aria-label="关闭导航">
              ×
            </button>
          </div>
          {drawer === "pages" ? (
            <div className="pdf-thumbs">
              {loaded.current
                ? Array.from({ length: Math.min(shown, 60) }, (_, index) => (
                    <PdfThumb key={index + 1} pdf={loaded.current as unknown as ThumbSource} page={index + 1} width={96} active={current === index + 1} onPick={jumpTo} />
                  ))
                : null}
            </div>
          ) : (
            <div className="pdf-outline">
              {outline === null ? (
                <div className="hint pdf-drawer-note">正在读取目录…</div>
              ) : outline.length ? (
                outline.map((entry, index) => (
                  <button key={`${entry.page}:${index}`} type="button" className="pdf-outline-item" style={{ paddingLeft: 10 + entry.depth * 12 }} onClick={() => jumpTo(entry.page)}>
                    {entry.title}
                  </button>
                ))
              ) : (
                <div className="hint pdf-drawer-note">这份文档没有目录</div>
              )}
            </div>
          )}
        </div>
      ) : null}
      <div className="pdf-scroll" ref={box} aria-label={title}>
        {error ? <div className="alert error">{error}</div> : null}
        {/* suspense={false}: keep the inline loading spinner and error message; react-pdf 11 otherwise throws into an Error Boundary. */}
        <Document
          file={url}
          options={PDF_OPTIONS}
          suspense={false}
          onLoadSuccess={(pdf) => {
            loaded.current = pdf as unknown as SearchablePdf;
            setPages(pdf.numPages);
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
          <span>{pages > 1 ? `第 ${current} / ${pages} 页` : `${pages} 页`}</span>
          <button type="button" onClick={() => setZoom((value) => Math.max(0.6, Math.round((value - 0.1) * 10) / 10))} aria-label="缩小" disabled={zoom <= 0.6}>
            −
          </button>
          <span className="pdf-zoom">{Math.round(zoom * 100)}%</span>
          <button type="button" onClick={() => setZoom((value) => Math.min(2, Math.round((value + 0.1) * 10) / 10))} aria-label="放大" disabled={zoom >= 2}>
            +
          </button>
          <button type="button" onClick={() => setFind(!find)} aria-label="在文档中查找" aria-pressed={find}>
            <IconSearch size={14} />
          </button>
          <button type="button" onClick={() => setDrawer(drawer ? null : "pages")} aria-label="页面列表与目录" aria-pressed={!!drawer}>
            <IconPages size={14} />
          </button>
        </div>
      ) : null}
    </div>
  );
}
