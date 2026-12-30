import { test } from "node:test";
import assert from "node:assert/strict";
import { canShareFile, fetchPhotoFile, shareFileName, sharePhotoFile } from "../src/public/sharePhoto.ts";

const file = new File(["x"], "x.jpg", { type: "image/jpeg" });

test("the extension follows the real type", () => {
  assert.equal(shareFileName("x.png", "image/jpeg"), "x.jpg");
  assert.equal(shareFileName("x.JPEG", "image/jpeg"), "x.JPEG");
  assert.equal(shareFileName("x.webp", "image/webp"), "x.webp");
  assert.equal(shareFileName("photo", "image/png"), "photo.png");
  assert.equal(shareFileName("x.png", "application/octet-stream"), "x.png");
});

test("fetchPhotoFile returns a File and bypasses the cache", async () => {
  let init: RequestInit | undefined;
  const fetchFn = (async (_url: string, i?: RequestInit) => {
    init = i;
    return new Response("abc", { headers: { "Content-Type": "image/jpeg" } });
  }) as typeof fetch;
  const result = await fetchPhotoFile(fetchFn, "https://s3/x", "a.png");
  assert.equal(result.name, "a.jpg");
  assert.equal(result.type, "image/jpeg");
  assert.equal(result.size, 3);
  assert.equal(init?.cache, "no-store");
  assert.equal(init?.credentials, "omit");
});

test("fetchPhotoFile throws on a non-2xx answer", async () => {
  const fetchFn = (async () => new Response("no", { status: 403 })) as typeof fetch;
  await assert.rejects(fetchPhotoFile(fetchFn, "https://s3/x", "a.jpg"), /403/);
});

test("canShareFile needs both APIs and a yes, and never throws", () => {
  const share = async () => {};
  assert.equal(canShareFile({}, file), false);
  assert.equal(canShareFile({ share }, file), false);
  assert.equal(canShareFile({ share, canShare: () => false }, file), false);
  assert.equal(canShareFile({ share, canShare: () => { throw new TypeError("no"); } }, file), false);
  assert.equal(canShareFile({ share, canShare: () => true }, file), true);
});

test("sharePhotoFile shares the file only", async () => {
  let data: unknown;
  const result = await sharePhotoFile({ share: async (d) => { data = d; } }, file);
  assert.equal(result, "shared");
  assert.deepEqual(data, { files: [file] });
});

for (const [name, expected] of [["AbortError", "cancelled"], ["NotAllowedError", "failed"]]) {
  test(`${name} is ${expected}`, async () => {
    const nav = { share: async () => { throw new DOMException("x", name); } };
    assert.equal(await sharePhotoFile(nav, file), expected);
  });
}
