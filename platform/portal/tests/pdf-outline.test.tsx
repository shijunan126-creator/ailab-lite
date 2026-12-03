// @vitest-environment jsdom
// A printed document's bookmarks reach the page they name, whether the destination is a name to resolve or
// the page itself, and an entry that cannot be resolved is left out instead of sending the reader to page 1.
import { expect, test } from "vitest";

import { outlineOf, type OutlineSource } from "../lib/pdf-outline";

const pdf = (): OutlineSource => ({
  getOutline: async () => [
    { title: "封面", dest: "cover" },
    { title: "第一章", dest: [{ num: 3 }], items: [{ title: "1.1 背景", dest: [{ num: 4 }] }, { title: "没头没脑" }] },
    { title: "", dest: [{ num: 1 }] },
    { title: "目标为空", dest: [null, { num: 2 }] },
    { title: "打不开的目标", dest: "missing" },
  ],
  getDestination: async (name: string) => (name === "cover" ? [{ num: 0 }] : null),
  getPageIndex: async (ref: unknown) => ((ref as { num?: number }).num ?? 0),
});

test("every bookmark names its page, nested entries keep their depth", async () => {
  expect(await outlineOf(pdf())).toEqual([
    { title: "封面", page: 1, depth: 0 },
    { title: "第一章", page: 4, depth: 0 },
    { title: "1.1 背景", page: 5, depth: 1 },
  ]);
});

test("a document without bookmarks is an empty list, not an error", async () => {
  expect(await outlineOf({ ...pdf(), getOutline: async () => null })).toEqual([]);
});
