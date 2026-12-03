"use client";

/** The quote a citation click or a reveal names, marked in the printed page it sits on, and the words a search
 * found. The native viewer used the same `CSS.highlights` registry, so both renderers mark text the same way;
 * a browser without it still jumps to the page, it just cannot underline the words. */
export const REVEAL_HIGHLIGHT = "ailab-reveal";
export const SEARCH_HIGHLIGHT = "ailab-search";

type Slice = { node: Text; from: number; to: number };

/** A page's text in reading order, one entry per text-layer span. The marked-content spans react-pdf emits
 * around real text are empty and would put gaps in the search for a quote. */
function slices(page: HTMLElement): Slice[] {
  const slices: Slice[] = [];
  let at = 0;
  for (const span of Array.from(page.querySelectorAll<HTMLElement>(".react-pdf__Page__textContent span"))) {
    if (span.getAttribute("aria-hidden") === "true") continue;
    const node = span.firstChild;
    if (!node || node.nodeType !== Node.TEXT_NODE) continue;
    const data = (node as Text).data;
    if (!data.trim()) continue;
    slices.push({ node: node as Text, from: at, to: at + data.length });
    at += data.length;
  }
  return slices;
}

/** Case- and whitespace-insensitive, keeping where each surviving character came from: the printed page breaks
 * the quote it holds across spans and lines, and a citation carries the text as the model wrote it. */
export function foldText(raw: string) {
  const chars: string[] = [];
  const origin: number[] = [];
  let gap = false;
  for (let i = 0; i < raw.length; i += 1) {
    const char = raw[i];
    if (/\s/.test(char)) {
      gap = true;
      continue;
    }
    if (gap && chars.length) {
      chars.push(" ");
      origin.push(i);
    }
    gap = false;
    chars.push(char.toLowerCase());
    origin.push(i);
  }
  return { text: chars.join(""), origin };
}

type Registry = { highlights?: Map<string, unknown> };

/** Marks every run of `quote` on that page; false when the page does not contain it (yet). */
export function markQuote(page: HTMLElement, quote: string, name: string = REVEAL_HIGHLIGHT): boolean {
  const registry = (globalThis as { CSS?: Registry }).CSS?.highlights;
  const HighlightClass = (globalThis as { Highlight?: new (...ranges: Range[]) => unknown }).Highlight;
  if (!registry || !HighlightClass) return false;
  const needle = foldText(quote).text.trim();
  if (!needle) return false;
  const parts = slices(page);
  const hay = foldText(parts.map((slice) => slice.node.data).join(""));
  const ranges: Range[] = [];
  for (let at = hay.text.indexOf(needle); at >= 0; at = hay.text.indexOf(needle, at + needle.length)) {
    const start = hay.origin[at];
    const end = hay.origin[at + needle.length - 1] + 1;
    for (const slice of parts) {
      const from = Math.max(start, slice.from);
      const to = Math.min(end, slice.to);
      if (from >= to) continue;
      const range = document.createRange();
      range.setStart(slice.node, from - slice.from);
      range.setEnd(slice.node, to - slice.from);
      ranges.push(range);
    }
  }
  if (!ranges.length) return false;
  registry.set(name, new HighlightClass(...ranges));
  return true;
}

/** Left over between documents: a mark belongs to the page that was open, not to the next one. */
export function clearHighlight(name: string = REVEAL_HIGHLIGHT) {
  (globalThis as { CSS?: Registry }).CSS?.highlights?.delete(name);
}
