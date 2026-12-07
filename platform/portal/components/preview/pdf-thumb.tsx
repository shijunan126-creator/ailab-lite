"use client";

import { useEffect, useRef, useState } from "react";

/** One page of the printed document, drawn small: the page list a reader picks from. It draws from the same
 * PDF.js document the pages do, so a thumbnail costs a canvas instead of a second copy of the document. */
export type ThumbSource = {
  getPage(page: number): Promise<{
    getViewport(input: { scale: number }): { width: number; height: number };
    render(input: { canvasContext: CanvasRenderingContext2D; viewport: unknown; transform?: number[] }): { promise: Promise<unknown>; cancel(): void };
  }>;
};

export default function PdfThumb({ pdf, page, width, active, onPick }: {
  pdf: ThumbSource;
  page: number;
  width: number;
  active: boolean;
  onPick: (page: number) => void;
}) {
  const button = useRef<HTMLButtonElement | null>(null);
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const [visible, setVisible] = useState(() => typeof IntersectionObserver === "undefined");

  useEffect(() => {
    if (visible) return;
    const element = button.current;
    if (!element || typeof IntersectionObserver === "undefined") {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setVisible(true);
          observer.disconnect();
        }
      },
      { rootMargin: "200px" },
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [visible]);

  useEffect(() => {
    if (!visible) return;
    let cancelled = false;
    let task: { promise: Promise<unknown>; cancel(): void } | undefined;
    void (async () => {
      const proxy = await pdf.getPage(page);
      const element = canvas.current;
      if (cancelled || !element) return;
      const ratio = Math.min(2, window.devicePixelRatio || 1);
      const viewport = proxy.getViewport({ scale: width / proxy.getViewport({ scale: 1 }).width });
      element.width = Math.round(viewport.width * ratio);
      element.height = Math.round(viewport.height * ratio);
      const context = element.getContext("2d");
      if (!context) return;
      task = proxy.render({ canvasContext: context, viewport, ...(ratio === 1 ? {} : { transform: [ratio, 0, 0, ratio, 0, 0] }) });
      await task.promise.catch(() => undefined);
    })().catch(() => undefined);
    return () => {
      cancelled = true;
      task?.cancel();
    };
  }, [pdf, page, width, visible]);

  return (
    <button ref={button} type="button" className={`pdf-thumb${active ? " on" : ""}`} onClick={() => onPick(page)} aria-label={`第 ${page} 页`} aria-current={active ? "page" : undefined}>
      <canvas ref={canvas} style={{ minHeight: Math.round(width * 1.414) }} />
      <span>{page}</span>
    </button>
  );
}
