"use client";

import { foldText, needsRunSpace } from "./pdf-highlight";

/** A browser search over a printed document: which pages hold the words, and the line each one sits in. */
export type PdfHit = { page: number; excerpt: string };

type PageProxy = { getTextContent(): Promise<{ items: { str?: string }[] }> };
export type SearchablePdf = { numPages: number; getPage(page: number): Promise<PageProxy> };

const CONTEXT = 16;

function joinItems(items: { str?: string }[]): string {
  const chunks: string[] = [];
  let prev = "";
  for (const item of items) {
    const str = item.str ?? "";
    if (!str) continue;
    if (prev && needsRunSpace(prev, str)) chunks.push(" ");
    chunks.push(str);
    prev = str;
  }
  return chunks.join("");
}

/** Every page is asked for its text, in order, until `limit` hits are found: a hit far down a long document
 * still names its page, and a cancellation stops the walk rather than waiting for it. */
export async function searchDocument(pdf: SearchablePdf, term: string, signal?: AbortSignal, limit = 100): Promise<PdfHit[]> {
  const needle = foldText(term).text.trim();
  const hits: PdfHit[] = [];
  if (!needle) return hits;
  for (let page = 1; page <= pdf.numPages && hits.length < limit; page += 1) {
    if (signal?.aborted) break;
    const { items } = await (await pdf.getPage(page)).getTextContent();
    const raw = joinItems(items);
    const hay = foldText(raw);
    for (let at = hay.text.indexOf(needle); at >= 0 && hits.length < limit; at = hay.text.indexOf(needle, at + needle.length)) {
      const start = hay.origin[at] ?? 0;
      const end = (hay.origin[at + needle.length - 1] ?? start) + 1;
      const from = Math.max(0, start - CONTEXT);
      const to = Math.min(raw.length, end + CONTEXT);
      hits.push({
        page,
        excerpt: `${from > 0 ? "…" : ""}${raw.slice(from, to).replace(/\s+/g, " ").trim()}${to < raw.length ? "…" : ""}`,
      });
    }
  }
  return hits;
}
