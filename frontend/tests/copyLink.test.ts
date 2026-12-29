import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { copyText } from "../src/public/copyLink.ts";

const original = Object.getOwnPropertyDescriptor(globalThis, "navigator")!;
const stubNavigator = (value: unknown) =>
  Object.defineProperty(globalThis, "navigator", { value, configurable: true });
afterEach(() => Object.defineProperty(globalThis, "navigator", original));

test("copies the text", async () => {
  const written: string[] = [];
  stubNavigator({ clipboard: { writeText: async (t: string) => { written.push(t); } } });
  assert.equal(await copyText("https://x/library/1?a=1#b"), true);
  assert.deepEqual(written, ["https://x/library/1?a=1#b"]);
});

test("false without a clipboard", async () => {
  stubNavigator({});
  assert.equal(await copyText("x"), false);
});

test("false when writing is refused", async () => {
  stubNavigator({ clipboard: { writeText: async () => { throw new Error("denied"); } } });
  assert.equal(await copyText("x"), false);
});
