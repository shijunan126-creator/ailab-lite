// @vitest-environment jsdom
// A search over the printed document walks its pages, in order, and names the page each hit sits on.
import { expect, test } from "vitest";

import { searchDocument, type SearchablePdf } from "../lib/pdf-search";

function pdf(pages: string[]): SearchablePdf {
  return {
    numPages: pages.length,
    async getPage(page: number) {
      // PDF.js hands out run by run, a run keeping the space that follows it.
      const runs = pages[page - 1].split(" ").map((str, at, all) => ({ str: at < all.length - 1 ? `${str} ` : str }));
      return { getTextContent: async () => ({ items: runs }) };
    },
  };
}

test("every page that holds the words is named, with the line it sits in", async () => {
  const hits = await searchDocument(pdf(["项目周报 本周完成", "预算 本周完成 三个里程碑", "无关"]), "本周完成");
  expect(hits.map((hit) => hit.page)).toEqual([1, 2]);
  expect(hits[1].excerpt).toContain("本周完成");
  expect(await searchDocument(pdf(["项目周报"]), "   ")).toEqual([]);
});

test("the search is case- and spacing-insensitive, like the mark it paints", async () => {
  const hits = await searchDocument(pdf(["Revenue grew by 12%"]), "revenue   grew");
  expect(hits).toHaveLength(1);
});

test("a cancellation stops the walk, and a limit stops the list", async () => {
  const long = pdf(Array.from({ length: 50 }, () => "重复"));
  expect(await searchDocument(long, "重复", undefined, 3)).toHaveLength(3);
  const controller = new AbortController();
  controller.abort();
  expect(await searchDocument(long, "重复", controller.signal)).toEqual([]);
});

test("search joins English runs without trailing spaces and keeps CJK runs unbroken", async () => {
  const split: SearchablePdf = {
    numPages: 2,
    async getPage(page: number) {
      return {
        getTextContent: async () => ({
          items: page === 1 ? [{ str: "Hello" }, { str: "World" }] : [{ str: "工作" }, { str: "总结" }],
        }),
      };
    },
  };
  expect((await searchDocument(split, "Hello World")).map((h) => h.page)).toEqual([1]);
  expect((await searchDocument(split, "工作总结")).map((h) => h.page)).toEqual([2]);
});
