// Waiting for the photo worker after an upload. Framework-free so the node test
// runner can import it.
import type { Image } from "../api/images.ts";

/** How long a freshly uploaded photo may take before the grid shows its processing tile. */
export const PHOTO_PREVIEW_GRACE_MS = 3000;
const PHOTO_PREVIEW_POLL_MS = 750;

/**
 * Waits up to `graceMs` for the worker to build the preview of an uploaded photo and
 * returns the newest state of the photo (still "processing" when the time ran out).
 * Each check is bounded by the time left: a slow request is aborted at the deadline.
 * A failed or aborted check returns the last known state; it never throws.
 */
export async function awaitPhotoPreview(
  libraryId: number,
  image: Image,
  get: (libraryId: number, imageId: number, signal?: AbortSignal) => Promise<Image>,
  graceMs = PHOTO_PREVIEW_GRACE_MS
): Promise<Image> {
  let latest = image;
  const deadline = Date.now() + graceMs;
  while (latest.processing_status === "processing" && Date.now() < deadline) {
    const wait = Math.min(PHOTO_PREVIEW_POLL_MS, Math.max(0, deadline - Date.now()));
    await new Promise((r) => setTimeout(r, wait));
    const left = deadline - Date.now();
    if (left <= 0) break;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timedOut = new Promise<null>((resolve) => {
      timer = setTimeout(() => {
        controller.abort();
        resolve(null);
      }, left);
    });
    try {
      // The race also ends the wait when `get` ignores the signal
      const next = await Promise.race([get(libraryId, image.id, controller.signal), timedOut]);
      if (next === null) return latest;
      latest = next;
    } catch {
      return latest;
    } finally {
      clearTimeout(timer);
    }
  }
  return latest;
}

/** True while a worker still builds the thumbnail/preview (photos) or probes (videos). */
export function isMediaProcessing(item: Pick<Image, "processing_status">): boolean {
  return item.processing_status === "processing";
}
