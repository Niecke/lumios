import { test } from "node:test";
import assert from "node:assert/strict";
import {
  PENDING_UPLOAD_MAX_MS,
  PENDING_UPLOAD_POLL_MS,
  addPendingUploads,
  isAwaitingUploads,
  pendingUploadPollInterval,
  startPendingUploads,
} from "../src/public/pendingUploads.ts";
import type { PublicImage, PublicLibraryPage } from "../src/api/public.ts";

const mk = (uuid: string, media_type: PublicImage["media_type"] = "photo"): PublicImage => ({
  uuid,
  filename: uuid,
  width: null,
  height: null,
  media_type,
  customer_state: "none",
  preview_url: null,
  thumb_url: null,
  download_url: null,
});
const page = (images: PublicImage[]): PublicLibraryPage => ({
  library: {
    uuid: "lib",
    name: "Gallery",
    finished_at: null,
    download_enabled: false,
    public_upload_enabled: true,
    video_uploads_enabled: false,
  },
  images,
  total: images.length,
  page: 1,
  page_size: 20,
  has_more: false,
});

test("nothing uploaded: no waiting", () => {
  assert.equal(startPendingUploads([]), null);
  assert.equal(isAwaitingUploads(null, [page([])]), false);
});

test("keeps polling until every uploaded photo is listed", () => {
  const pending = startPendingUploads(["a", "b"], 0);
  assert.equal(isAwaitingUploads(pending, undefined, 1), true);
  assert.equal(isAwaitingUploads(pending, [page([mk("old")])], 1), true);
  assert.equal(isAwaitingUploads(pending, [page([mk("a"), mk("old")])], 1), true);
  assert.equal(isAwaitingUploads(pending, [page([mk("b"), mk("a"), mk("old")])], 1), false);
});

test("a video with the same uuid does not count as the photo", () => {
  const pending = startPendingUploads(["a"], 0);
  assert.equal(isAwaitingUploads(pending, [page([mk("a", "video")])], 1), true);
});

test("stops after the time limit (a failed photo never appears)", () => {
  const pending = startPendingUploads(["a"], 0);
  assert.equal(isAwaitingUploads(pending, [page([])], PENDING_UPLOAD_MAX_MS - 1), true);
  assert.equal(isAwaitingUploads(pending, [page([])], PENDING_UPLOAD_MAX_MS), false);
});

test("the poll interval grows with the loaded pages (rate limit 30/min)", () => {
  const pending = startPendingUploads(["a"], 0);
  assert.equal(pendingUploadPollInterval(null, [page([])], 1), false);
  assert.equal(pendingUploadPollInterval(pending, undefined, 1), PENDING_UPLOAD_POLL_MS);
  assert.equal(pendingUploadPollInterval(pending, [page([])], 1), PENDING_UPLOAD_POLL_MS);
  assert.equal(
    pendingUploadPollInterval(pending, [page([]), page([]), page([])], 1),
    3 * PENDING_UPLOAD_POLL_MS
  );
  assert.equal(pendingUploadPollInterval(pending, [page([mk("a")])], 1), false);
});

test("a second batch adds to the first and extends the deadline", () => {
  const first = startPendingUploads(["a", "b"], 1000);
  const both = addPendingUploads(first, ["c"], 5000);
  assert.deepEqual(both, { uuids: ["a", "b", "c"], until: 5000 + PENDING_UPLOAD_MAX_MS });
  assert.equal(isAwaitingUploads(both, [page([mk("c")])], 6000), true);
  assert.equal(isAwaitingUploads(both, [page([mk("a"), mk("b"), mk("c")])], 6000), false);
});

test("a batch without photos keeps waiting for the earlier one", () => {
  const first = startPendingUploads(["a"], 1000);
  assert.equal(addPendingUploads(first, [], 2000), first);
  assert.equal(addPendingUploads(null, [], 2000), null);
});

test("an expired wait is not carried into the next batch", () => {
  const first = startPendingUploads(["a"], 0);
  assert.deepEqual(addPendingUploads(first, ["b"], PENDING_UPLOAD_MAX_MS + 1), {
    uuids: ["b"],
    until: 2 * PENDING_UPLOAD_MAX_MS + 1,
  });
});
