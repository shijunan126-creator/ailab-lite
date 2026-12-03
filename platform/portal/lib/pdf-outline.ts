"use client";

/** A printed document's bookmarks: the entries its author put in it, and the page each one names.
 *
 * PDF.js hands a destination either as a name to resolve or as an array whose first item is the page; both
 * shapes reach the same page number, and an entry whose destination cannot be resolved is left out rather than
 * sending the reader to page 1. */
export type OutlineEntry = { title: string; page: number; depth: number };

type Destination = string | unknown[] | null;
type Item = { title?: string; dest?: Destination; items?: Item[] };

export type OutlineSource = {
  getOutline(): Promise<Item[] | null>;
  getDestination(name: string): Promise<unknown[] | null>;
  getPageIndex(ref: unknown): Promise<number>;
};

const MAX_ENTRIES = 500;

async function pageOf(pdf: OutlineSource, dest: Destination): Promise<number> {
  const target = typeof dest === "string" ? await pdf.getDestination(dest) : Array.isArray(dest) ? dest : null;
  const ref = target?.[0];
  if (typeof ref === "number") return ref + 1;
  if (!ref) return 0;
  const index = await pdf.getPageIndex(ref);
  return Number.isInteger(index) ? index + 1 : 0;
}

/** Every entry, in reading order, with the depth the author nested it at. */
export async function outlineOf(pdf: OutlineSource, items?: Item[] | null, depth = 0, into: OutlineEntry[] = []): Promise<OutlineEntry[]> {
  if (into.length >= MAX_ENTRIES) return into;
  const list = items ?? (depth === 0 ? await pdf.getOutline() : null);
  for (const item of list || []) {
    if (into.length >= MAX_ENTRIES) break;
    const title = (item.title || "").trim();
    const page = title ? await pageOf(pdf, item.dest) : 0;
    if (title && page) into.push({ title, page, depth });
    if (item.items?.length) await outlineOf(pdf, item.items, depth + 1, into);
  }
  return into;
}
