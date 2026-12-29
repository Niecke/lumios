import { test } from "node:test";
import assert from "node:assert/strict";
import type { TFunction } from "i18next";
import { getApiErrorMessage, isKnownApiError } from "../src/api/errors.ts";

test("isKnownApiError: messages from the EXACT table are known", () => {
  assert.equal(isKnownApiError(new Error("Library not found")), true);
  assert.equal(isKnownApiError(new Error("Image not found")), true);
});

test("isKnownApiError: codes from the CODES table are known", () => {
  assert.equal(isKnownApiError({ code: "token_expired" }), true);
});

test("isKnownApiError: a rate-limited request (HTML 429) is not known", () => {
  assert.equal(isKnownApiError(new Error("Request failed (429)")), false);
});

test("isKnownApiError: a network failure is not known", () => {
  assert.equal(isKnownApiError(new TypeError("Failed to fetch")), false);
});

test("isKnownApiError: prototype keys and empty values are not known", () => {
  assert.equal(isKnownApiError(new Error("constructor")), false);
  assert.equal(isKnownApiError({ code: "constructor" }), false);
  assert.equal(isKnownApiError(null), false);
  assert.equal(isKnownApiError(undefined), false);
  assert.equal(isKnownApiError({}), false);
});

test("getApiErrorMessage still maps known messages", () => {
  const t = ((key: string) => key) as unknown as TFunction;
  assert.equal(getApiErrorMessage(new Error("Library not found"), t), "errors.libraryNotFound");
});

test("gallery password errors are translated", () => {
  const t = ((key: string) => key) as unknown as TFunction;
  const locked = Object.assign(new Error("Gallery password required"), {
    code: "gallery_password_required",
  });
  assert.equal(getApiErrorMessage(locked, t), "errors.galleryPasswordRequired");
  for (const [message, key] of [
    ["Wrong gallery password", "errors.wrongGalleryPassword"],
    ["Too many attempts. Please try again later.", "errors.tooManyAttempts"],
    ["Password is required", "errors.passwordRequired"],
    ["password must be a string or null", "errors.galleryPasswordInvalid"],
    ["Gallery password must be between 6 and 128 characters", "errors.galleryPasswordLength"],
  ]) {
    assert.equal(getApiErrorMessage(new Error(message), t), key);
  }
});
