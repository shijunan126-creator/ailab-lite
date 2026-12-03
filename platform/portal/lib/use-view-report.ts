"use client";

import { useEffect, useRef } from "react";
import { api } from "./api";
import type { CapturePage } from "./pdf-capture";
import { registerView } from "./office-views";

/** What the API keeps for the model: which document, at which version, and where the reader is. */
export type ViewSource = { fileId: string } | { runId: string; path: string };
export type ViewPoint = { at: string; selection?: { at: string; text: string } | null };

const RENEW_MS = 180_000; // the API forgets a view 600 s after its last report
const RESUME_MS = 60_000; // coming back to the page reports at once unless the last report is recent
const DEBOUNCE_MS = 600; // a page turn or a selection settles before one request goes out
const REQUEST_MS = 15_000; // a report that has not answered by then is abandoned

/** Every report on this page carries a larger sequence than the last, whatever view it belongs to: the API
 * orders a view's reports by it, so a request abandoned at its deadline can never land over a newer one. */
let sequence = 0;

/** Tell the API what the reader is looking at: get_view, the citation checks and the context the model
 * receives all read it. The binding lives as long as the document and the conversation do; a page turn or a
 * selection reports again without opening a new one. A `capture` is registered under the same id, so the
 * model's capture_view reaches the pane that is actually on screen: one id, one document, one picture. */
export function useViewReport({ conversationId, source, version, point, capture }: {
  conversationId?: string | null;
  source?: ViewSource | null;
  /** The document revision the reader is looking at; nothing is reported until it is known. */
  version?: string | null;
  point?: ViewPoint | null;
  /** Photographs a page of the same document, for capture_view. */
  capture?: CapturePage | null;
}) {
  const latest = useRef({ conversationId, source, version, point });
  latest.current = { conversationId, source, version, point };
  // The capture arrives from the renderer a render later than the binding does, and a caller re-rendering
  // must not reopen the view to pick it up.
  const shutter = useRef(capture);
  shutter.current = capture;
  // The binding follows the document, not the object that names it: a caller re-rendering with a fresh
  // literal must not close and reopen the view.
  const key = source ? ("fileId" in source ? `file:${source.fileId}` : `run:${source.runId}:${source.path}`) : "";
  const flushRef = useRef<() => void>(() => {});
  const lastAt = useRef(Number.NEGATIVE_INFINITY);

  useEffect(() => {
    if (!conversationId || !key) return;
    const id = crypto.randomUUID();
    let closed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inflight: AbortController | null = null;
    let again = false;
    const flush = () => {
      clearTimeout(timer);
      const now = latest.current;
      if (closed || !now.source || !now.version || !now.point) return;
      if (document.visibilityState !== "visible") return;
      if (inflight) return void (again = true);
      lastAt.current = Date.now();
      const body = {
        view_id: id,
        sequence: ++sequence,
        ...("fileId" in now.source ? { file_id: now.source.fileId } : { run_id: now.source.runId, path: now.source.path }),
        version: now.version,
        at: now.point.at,
        selection: now.point.selection ? { at: now.point.selection.at, text: now.point.selection.text.slice(0, 4000) } : null,
        representation_revision: `${now.version}:light`,
      };
      const controller = (inflight = new AbortController());
      const deadline = setTimeout(() => controller.abort(), REQUEST_MS);
      void api(`/v1/conversations/${now.conversationId}/view`, { method: "PUT", body: JSON.stringify(body), signal: controller.signal })
        .catch(() => undefined)
        .finally(() => {
          clearTimeout(deadline);
          inflight = null;
          if (closed) return;
          if (again) {
            again = false;
            flush();
          } else timer = setTimeout(flush, RENEW_MS);
        });
    };
    const schedule = () => {
      clearTimeout(timer);
      timer = setTimeout(flush, DEBOUNCE_MS);
    };
    flushRef.current = schedule;
    // The picture names the version the report does, so a capture can never be read as this document
    // after it changed underneath the pane.
    const release = registerView(id, async (at, maxWidth) => {
      const shot = shutter.current?.(at, maxWidth);
      if (!shot) throw new Error("查看器尚未显示这一页");
      return { ...shot, version: latest.current.version || "" };
    });
    schedule();
    const onVisibility = () => {
      if (document.visibilityState !== "visible") return clearTimeout(timer);
      if (Date.now() - lastAt.current >= RESUME_MS) flush();
      else schedule();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      closed = true;
      clearTimeout(timer);
      inflight?.abort();
      release();
      document.removeEventListener("visibilitychange", onVisibility);
      // Releasing the id closes it for good: a report still on its way can no longer land.
      void api(`/v1/conversations/${conversationId}/view?view_id=${encodeURIComponent(id)}`, { method: "DELETE", keepalive: true })
        .catch(() => undefined);
    };
  }, [conversationId, key, version]);

  // A page turn or a new selection reports again without restarting the binding.
  useEffect(() => {
    if (point) flushRef.current();
  }, [point?.at, point?.selection?.text]);
}
