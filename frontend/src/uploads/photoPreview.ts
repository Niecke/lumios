// Waiting for the photo worker after an upload. Framework-free so the node test
// runner can import it.
import type { Image } from "../api/images.ts";

/** How long a freshly uploaded photo may take before the grid shows its processing tile. */
export const PHOTO_PREVIEW_GRACE_MS = 3000;
const PHOTO_PREVIEW_POLL_MS = 750;

/**
 * Waits up to `graceMs` for the worker to build the preview of an uploaded photo and
 * returns the newest state of the photo (still "processing" when the time ran out).
 * A failed check returns the last known state; it never throws.
 */
export async function awaitPhotoPreview(
  libraryId: number,
  image: Image,
  get: (libraryId: number, imageId: number) => Promise<Image>,
  graceMs = PHOTO_PREVIEW_GRACE_MS
): Promise<Image> {
  let latest = image;
  const deadline = Date.now() + graceMs;
  while (latest.processing_status === "processing" && Date.now() < deadline) {
    const wait = Math.min(PHOTO_PREVIEW_POLL_MS, Math.max(0, deadline - Date.now()));
    await new Promise((r) => setTimeout(r, wait));
    try {
      latest = await get(libraryId, image.id);
    } catch {
      return latest;
    }
  }
  return latest;
}

/** True while a worker still builds the thumbnail/preview (photos) or probes (videos). */
export function isMediaProcessing(item: Pick<Image, "processing_status">): boolean {
  return item.processing_status === "processing";
}
