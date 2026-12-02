import { test, mock } from "node:test";
import assert from "node:assert/strict";
import type { Image } from "../src/api/images.ts";

import { awaitPhotoPreview, isMediaProcessing } from "../src/uploads/photoPreview.ts";

const photo = (status: Image["processing_status"]): Image => ({
  id: 7,
  uuid: "p",
  filename: "p.jpg",
  content_type: "image/jpeg",
  size: 1,
  width: null,
  height: null,
  media_type: "photo",
  processing_status: status,
  customer_state: "none",
  is_external: false,
  created_at: "2026-01-01T00:00:00",
  original_url: "o",
  preview_url: null,
  thumb_url: null,
});

test("returns at once for a photo that is not processing", async () => {
  let calls = 0;
  const ready = photo("ready");
  assert.equal(await awaitPhotoPreview(1, ready, async () => (calls++, ready), 3000), ready);
  assert.equal(calls, 0);
});

test("polls until the preview is ready", async () => {
  const states = [photo("processing"), { ...photo("ready"), thumb_url: "t" }];
  const seen: number[] = [];
  const result = await awaitPhotoPreview(1, photo("processing"), async (lib, id) => {
    seen.push(lib, id);
    return states.shift()!;
  });
  assert.equal(result.processing_status, "ready");
  assert.deepEqual(seen, [1, 7, 1, 7]);
});

test("gives up after the grace period and returns the processing state", async () => {
  mock.timers.enable({ apis: ["setTimeout", "Date"] });
  try {
    let calls = 0;
    const pending = awaitPhotoPreview(1, photo("processing"), async () => {
      calls++;
      return photo("processing");
    }, 3000);
    for (let i = 0; i < 10; i++) {
      mock.timers.tick(750);
      await new Promise((r) => setImmediate(r));
    }
    const result = await pending;
    assert.equal(result.processing_status, "processing");
    assert.equal(calls, 4);
  } finally {
    mock.timers.reset();
  }
});

test("a failed check returns the last known state", async () => {
  const result = await awaitPhotoPreview(1, photo("processing"), async () => {
    throw new Error("offline");
  });
  assert.equal(result.processing_status, "processing");
});

test("isMediaProcessing", () => {
  assert.equal(isMediaProcessing(photo("processing")), true);
  for (const s of ["ready", "failed", "uploading", undefined] as const) {
    assert.equal(isMediaProcessing(photo(s)), false);
  }
});
