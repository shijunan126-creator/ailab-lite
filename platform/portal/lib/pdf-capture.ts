"use client";

/** A picture of one printed page: what a capture_view client call sends back to the model. */
export type PageCapture = { data: string; width: number; height: number; at: string };
export type CapturePage = (at: string | null, maxWidth: number) => PageCapture | null;

const NAMED = /^(?:page|slide):(\d+)$/;

/** The page the reader is on when the model did not name one: the last page that starts above the
 * reading line, measured the way the page pill reads it. */
function pageOnScreen(root: HTMLElement): number {
  const line = root.getBoundingClientRect().top + root.clientHeight * 0.15;
  let best = 0;
  for (const element of Array.from(root.querySelectorAll<HTMLElement>(".pdf-page"))) {
    const number = Number(element.dataset.pageNumber) || 0;
    if (number && element.getBoundingClientRect().top <= line) best = number;
  }
  return best || 1;
}

/** One page of the printed render as a PNG data URL, scaled down to `maxWidth` when it is wider.
 * Null when that page has no canvas yet: the caller answers "the viewer is closed" rather than an
 * empty picture, which is what the native viewer did when it could not rasterize. */
export function capturePdfPage(root: HTMLElement | null, at: string | null, maxWidth: number): PageCapture | null {
  if (!root) return null;
  const named = at ? NAMED.exec(at) : null;
  const page = named ? Number(named[1]) : pageOnScreen(root);
  const canvas = root.querySelector<HTMLCanvasElement>(`.pdf-page[data-page-number="${page}"] canvas`);
  if (!canvas || !canvas.width || !canvas.height) return null;
  let shot = canvas;
  const scale = maxWidth / canvas.width;
  if (scale < 1) {
    const smaller = document.createElement("canvas");
    smaller.width = Math.max(1, Math.round(canvas.width * scale));
    smaller.height = Math.max(1, Math.round(canvas.height * scale));
    const context = smaller.getContext("2d");
    if (context) {
      context.drawImage(canvas, 0, 0, smaller.width, smaller.height);
      shot = smaller;
    }
  }
  let url: string;
  try {
    url = shot.toDataURL("image/png");
  } catch {
    return null; // a canvas the browser refuses to read has no picture to give
  }
  // The API decodes the bytes strictly: what it takes is the base64 of the PNG, not a data: URL around it.
  const data = url.startsWith("data:image/png") ? url.slice(url.indexOf(",") + 1) : "";
  if (!data) return null;
  return { data, width: shot.width, height: shot.height, at: `page:${page}` };
}
