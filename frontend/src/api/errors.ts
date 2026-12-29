// errors.ts — translate backend error strings for display.
//
// The API keeps returning English strings (stable contract, also used by the
// admin side). The frontend maps the known ones to translation keys; anything
// unknown is shown as the backend sent it.

import type { TFunction } from "i18next";

const EXACT: Record<string, string> = {
  "Activation token has expired": "errors.tokenExpired",
  "Current password is incorrect": "errors.currentPasswordIncorrect",
  "User not yet activated": "errors.userNotYetActivated",
  "Invalid email or password": "errors.invalidCredentials",
  "Invalid credentials": "errors.invalidCredentials",
  "An account with this email already exists": "errors.accountAlreadyExists",
  "Library not found": "errors.libraryNotFound",
  "Library is already marked as finished": "errors.libraryAlreadyFinished",
  "You must like at least one photo before finishing": "errors.mustLikeAtLeastOne",
  "Downloads are not enabled for this library": "errors.downloadsNotEnabled",
  "Public uploads are not enabled for this library": "errors.publicUploadsNotEnabled",
  "Watermark must be a PNG image": "errors.watermarkMustBePng",
  "Watermark file too large (max 5 MB)": "errors.watermarkTooLarge",
  "Watermark dimensions too large (max 64 megapixels)": "errors.watermarkDimensionsTooLarge",
  "Image dimensions too large (max 64 megapixels)": "errors.imageDimensionsTooLarge",
  "Storage error. Please try again.": "errors.storageError",
  "Invalid or missing language": "errors.invalidLanguage",
  "Video processing timed out": "errors.videoTimeout",
  "Upload network error": "errors.uploadNetwork",
  "Network error": "errors.uploadNetwork",
  "Upload aborted": "errors.uploadAborted",
  "Image not found": "errors.imageNotFound",
  "Video not found": "errors.videoNotFound",
  "Video uploads are not enabled": "errors.videoUploadsNotEnabled",
  "Invalid Google token": "errors.invalidGoogleToken",
  "Invalid or expired code": "errors.invalidCode",
  "Invalid activation token": "errors.invalidActivationToken",
  "No file selected": "errors.noFile",
  "No file provided": "errors.noFile",
  "File content does not match its declared type": "errors.fileTypeMismatch",
  "Uploaded file does not match the declared size": "errors.fileSizeMismatch",
  "File is not a valid PNG image": "errors.watermarkMustBePng",
  "Unable to submit ticket. Please try again later.": "errors.ticketSubmitFailed",
  "Unable to submit feedback. Please try again later.": "errors.feedbackSubmitFailed",
  "Missing credential": "errors.missingCredential",
  "Invalid sign-in request": "errors.invalidSignInRequest",
  "Could not verify Google token": "errors.googleVerifyFailed",
  "Email and password are required": "errors.emailPasswordRequired",
  "Email is required": "errors.emailRequired",
  "Invalid email address": "errors.invalidEmail",
  "Current and new passwords are required": "errors.passwordsRequired",
  "Password change is only available for local accounts": "errors.passwordChangeLocalOnly",
  "subject is required": "errors.subjectRequired",
  "body is required": "errors.bodyRequired",
  "rating is required": "errors.ratingRequired",
  "Account deactivated": "errors.accountDeactivated",
  "Token expired": "errors.sessionExpired",
  "Session expired": "errors.sessionExpired",
  "A watermark run is already in progress": "errors.watermarkRunActive",
  "File is still being checked": "errors.fileBeingChecked",
  "Could not start the watermark run. Please try again.": "errors.watermarkRunNotStarted",
  "Wrong gallery password": "errors.wrongGalleryPassword",
  "Too many attempts. Please try again later.": "errors.tooManyAttempts",
  "Password is required": "errors.passwordRequired",
  "password must be a string or null": "errors.galleryPasswordInvalid",
  "Gallery password must be between 6 and 128 characters": "errors.galleryPasswordLength",
};

const CODES: Record<string, string> = {
  token_expired: "errors.tokenExpired",
  gallery_password_required: "errors.galleryPasswordRequired",
};

// Own keys only: a message like "constructor" must not hit Object.prototype.
function hasKey(table: Record<string, string>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(table, key);
}

// An error kept in component state: a translation key or an error from the API.
// Translated at render time, so a language switch on the page updates the text.
export type DisplayError = { key: string } | { error: unknown };

export function displayErrorMessage(display: DisplayError, t: TFunction): string {
  return "key" in display ? t(display.key) : getApiErrorMessage(display.error, t);
}

// True when the error carries a code or message this module translates. Callers
// use it to show their own text for anything else (network failures, HTML error
// pages such as Flask-Limiter's 429 that become "Request failed (429)").
export function isKnownApiError(error: unknown): boolean {
  const err = error as { message?: unknown; code?: unknown } | null | undefined;
  if (typeof err?.code === "string" && hasKey(CODES, err.code)) return true;
  return typeof err?.message === "string" && hasKey(EXACT, err.message);
}

export function getApiErrorMessage(error: unknown, t: TFunction): string {
  const err = error as { message?: string; code?: string } | null | undefined;
  if (err?.code && hasKey(CODES, err.code)) return t(CODES[err.code]);

  const message = err?.message;
  if (!message) return t("errors.unknown");
  if (hasKey(EXACT, message)) return t(EXACT[message]);
  if (/not yet activated/i.test(message)) return t("errors.userNotYetActivated");

  const failed = message.match(/^(Request|Upload) failed \((\d+)\)$/);
  if (failed) return t("errors.requestFailed", { status: failed[2] });

  const tooLarge = message.match(/^File too large \(max (\d+) MB\)$/);
  if (tooLarge) return t("errors.fileTooLarge", { max: Number(tooLarge[1]) });

  const maxLength = message.match(/(?:name|body|subject) must be (\d+) characters or fewer/i);
  if (maxLength) return t("errors.maxLength", { max: Number(maxLength[1]) });

  return message;
}
