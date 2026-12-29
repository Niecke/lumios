import { test } from "node:test";
import assert from "node:assert/strict";
import { isGalleryLocked, retryPublicLibrary } from "../src/public/galleryLock.ts";

const locked = Object.assign(new Error("Gallery password required"), {
  status: 401,
  code: "gallery_password_required",
});

test("isGalleryLocked: only the gallery password code counts", () => {
  assert.equal(isGalleryLocked(locked), true);
  assert.equal(isGalleryLocked(Object.assign(new Error("Token expired"), { status: 401 })), false);
  assert.equal(isGalleryLocked(new Error("Library not found")), false);
  assert.equal(isGalleryLocked(null), false);
  assert.equal(isGalleryLocked(undefined), false);
});

test("retryPublicLibrary: a locked gallery is not retried", () => {
  assert.equal(retryPublicLibrary(0, locked), false);
});

test("retryPublicLibrary: other errors keep the default of three retries", () => {
  const error = new TypeError("Failed to fetch");
  assert.equal(retryPublicLibrary(0, error), true);
  assert.equal(retryPublicLibrary(2, error), true);
  assert.equal(retryPublicLibrary(3, error), false);
});
