// @vitest-environment jsdom
// Clicking a citation jumps to the printed page it names and marks the words it quotes, like the native viewer
// did; a quote the page does not contain leaves the page unmarked rather than failing the jump.
import { afterEach, expect, test, vi } from "vitest";

import { clearHighlight, markQuote } from "../lib/pdf-highlight";

class FakeHighlight {
  ranges: Range[];
  constructor(...ranges: Range[]) {
    this.ranges = ranges;
  }
}

const registry = new Map<string, FakeHighlight>();

function page(...lines: string[]) {
  const element = document.createElement("div");
  element.className = "pdf-page";
  const layer = document.createElement("div");
  layer.className = "react-pdf__Page__textContent";
  for (const line of lines) {
    const marked = document.createElement("span");
    marked.setAttribute("aria-hidden", "true");
    layer.append(marked);
    const span = document.createElement("span");
    span.textContent = line;
    layer.append(span);
  }
  element.append(layer);
  return element;
}

vi.stubGlobal("CSS", { highlights: registry });
vi.stubGlobal("Highlight", FakeHighlight);
afterEach(() => registry.clear());

test("the quoted words are marked on the page, across the spans they were printed in", () => {
  const printed = page("项目周报：本周完成", "了三个里程碑。");
  expect(markQuote(printed, "本周完成了三个")).toBe(true);
  const mark = registry.get("ailab-reveal")!;
  expect(mark.ranges.length).toBe(2);
  expect(mark.ranges.map((range) => range.toString()).join("")).toBe("本周完成了三个");
});

test("the citation carries the model's spacing and case, the page carries its own", () => {
  expect(markQuote(page("Revenue   grew by 12%"), "revenue grew")).toBe(true);
});

test("a quote the page does not print leaves it unmarked, and closing the page removes the mark", () => {
  const printed = page("项目周报");
  expect(markQuote(printed, "不存在的段落")).toBe(false);
  expect(registry.has("ailab-reveal")).toBe(false);
  expect(markQuote(printed, "项目")).toBe(true);
  clearHighlight();
  expect(registry.has("ailab-reveal")).toBe(false);
});

test("English words split across adjacent spans without trailing spaces still match", () => {
  const printed = page("Revenue", "grew", "by 12%");
  expect(markQuote(printed, "Revenue grew by 12%")).toBe(true);
  const mark = registry.get("ailab-reveal")!;
  expect(mark.ranges.map((range) => range.toString())).toEqual(["Revenue", "grew", "by 12%"]);
});
