// @vitest-environment jsdom
// The model's get_view, the citation checks and the context it receives all read what the reader is looking at.
// A printed page reports it like the native viewer did: the document, its revision, the page and the selection.
import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

type Call = { url: string; method?: string; body?: string };
const calls: Call[] = [];

vi.mock("../lib/api", () => ({
  api: vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, method: init?.method, body: init?.body as string });
    return {};
  }),
}));

import { useViewReport } from "../lib/use-view-report";
import { captureView, hasView } from "../lib/office-views";

function Pane({ at, text }: { at: string; text?: string }) {
  useViewReport({
    conversationId: "c1",
    source: { fileId: "f1" },
    version: "v1",
    point: { at, selection: text ? { at, text } : null },
  });
  return null;
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

afterEach(() => { cleanup(); calls.length = 0; });

test("the page and the selection are reported, and the view is released when the document closes", async () => {
  const view = render(<Pane at="page:2" text="项目周报" />);
  await wait(900);
  const put = calls.find((call) => call.method === "PUT");
  expect(put).toBeTruthy();
  expect(JSON.parse(put!.body!)).toMatchObject({
    file_id: "f1",
    version: "v1",
    at: "page:2",
    selection: { at: "page:2", text: "项目周报" },
  });

  view.unmount();
  await wait(50);
  expect(calls.some((call) => call.method === "DELETE" && call.url.includes("view_id="))).toBe(true);
});

test("the reported view is the one the model's capture photographs", async () => {
  const shutter = vi.fn(() => ({ data: "data:image/png;base64,AA", width: 800, height: 1100, at: "page:2" }));
  function Captured() {
    useViewReport({ conversationId: "c2", source: { fileId: "f2" }, version: "v2", point: { at: "page:2", selection: null }, capture: shutter });
    return null;
  }
  render(<Captured />);
  await wait(900);
  const put = calls.find((call) => call.method === "PUT");
  const viewId = JSON.parse(put!.body!).view_id as string;
  expect(hasView(viewId)).toBe(true);
  expect(await captureView(viewId, "page:2", 1600)).toMatchObject({ at: "page:2", width: 800, height: 1100, version: "v2" });
  expect(shutter).toHaveBeenCalledWith("page:2", 1600);
});

test("a page turn reports again without opening a second view", async () => {
  const view = render(<Pane at="page:1" />);
  await wait(900);
  view.rerender(<Pane at="page:2" />);
  await wait(900);
  const puts = calls.filter((call) => call.method === "PUT").map((call) => JSON.parse(call.body!));
  expect(puts.length).toBeGreaterThanOrEqual(2);
  expect(new Set(puts.map((body) => body.view_id)).size).toBe(1);
  expect(puts.at(-1).at).toBe("page:2");
  expect(puts[1].sequence).toBeGreaterThan(puts[0].sequence);
});
