// @vitest-environment jsdom
// A capture_view client call photographs the printed page the reader is on: the pane that reports the view
// is the one that hands back the picture, so no second renderer is needed to answer it.
import { afterEach, expect, test, vi } from "vitest";

import { capturePdfPage } from "../lib/pdf-capture";

const PNG = "iVBORw0KGgo="; // the bytes only: the API decodes them, it does not read a data: URL
const DATA_URL = `data:image/png;base64,${PNG}`;

function printed(number: number, top: number, width = 900, height = 1200) {
  const wrapper = document.createElement("div");
  wrapper.className = "pdf-page";
  wrapper.dataset.pageNumber = String(number);
  wrapper.getBoundingClientRect = () => ({ top, left: 0, bottom: top + height, right: width, width, height, x: 0, y: top, toJSON: () => ({}) });
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  canvas.toDataURL = () => DATA_URL;
  wrapper.append(canvas);
  return wrapper;
}

function scroll(...pages: HTMLElement[]) {
  const box = document.createElement("div");
  box.className = "pdf-scroll";
  box.getBoundingClientRect = () => ({ top: 0, left: 0, bottom: 600, right: 800, width: 800, height: 600, x: 0, y: 0, toJSON: () => ({}) });
  Object.defineProperty(box, "clientHeight", { value: 600 });
  box.append(...pages);
  return box;
}

afterEach(() => { document.body.innerHTML = ""; vi.restoreAllMocks(); });

test("the page the model names is photographed, whatever page is on screen", () => {
  const root = scroll(printed(1, -4000), printed(2, 0));
  const shot = capturePdfPage(root, "page:1", 1600);
  expect(shot).toMatchObject({ data: PNG, width: 900, height: 1200, at: "page:1" });
});

test("without a page it photographs the one the reader is on", () => {
  const root = scroll(printed(1, -2000), printed(2, 40), printed(3, 3000));
  expect(capturePdfPage(root, null, 1600)).toMatchObject({ at: "page:2" });
});

test("a page the browser has not printed yet is not answered with another page's picture", () => {
  const empty = document.createElement("div");
  empty.className = "pdf-page";
  empty.dataset.pageNumber = "2";
  const root = scroll(printed(1, 0), empty);
  expect(capturePdfPage(root, "page:2", 1600)).toBeNull();
  expect(capturePdfPage(null, null, 1600)).toBeNull();
});

test("a picture wider than asked for is scaled down, and still names its page", () => {
  const drawn: number[] = [];
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    drawImage: (_source: unknown, _x: number, _y: number, width: number) => drawn.push(width),
  } as unknown as CanvasRenderingContext2D);
  // jsdom does not encode: the scaled picture is the prototype's answer, like the browser would give.
  vi.spyOn(HTMLCanvasElement.prototype, "toDataURL").mockReturnValue(DATA_URL);
  const root = scroll(printed(1, 0, 2400, 3200));
  const shot = capturePdfPage(root, "page:1", 1200);
  expect(drawn).toEqual([1200]);
  expect(shot).toMatchObject({ width: 1200, height: 1600, at: "page:1" });
});
