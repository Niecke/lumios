// Customer uploads in the public gallery: a photo is listed only once the photo
// worker has built its preview, so the gallery polls until the uploaded photos
// appear. Framework-free so the node test runner can import it.
import type { PublicLibraryPage } from "../api/public.ts";

/** Poll interval of the public gallery while uploaded photos are still processed. */
export const PENDING_UPLOAD_POLL_MS = 3000;
/** After this long the gallery stops waiting (a photo that failed never appears). */
export const PENDING_UPLOAD_MAX_MS = 60_000;

export interface PendingUploads {
  uuids: string[];
  until: number;
}

/** Starts waiting for these photos, or returns null when there is nothing to wait for. */
export function startPendingUploads(
  uuids: string[],
  now = Date.now(),
  maxMs = PENDING_UPLOAD_MAX_MS
): PendingUploads | null {
  return uuids.length > 0 ? { uuids, until: now + maxMs } : null;
}

/**
 * Adds a new upload batch to the photos still awaited: the earlier batch keeps
 * being waited for, and the deadline moves to now + maxMs. A batch without
 * photos (only videos) leaves the current wait as it is.
 */
export function addPendingUploads(
  current: PendingUploads | null,
  uuids: string[],
  now = Date.now(),
  maxMs = PENDING_UPLOAD_MAX_MS
): PendingUploads | null {
  if (uuids.length === 0) return current;
  const earlier = current !== null && now < current.until ? current.uuids : [];
  return startPendingUploads([...new Set([...earlier, ...uuids])], now, maxMs);
}

/**
 * True while the gallery should keep polling: some uploaded photo is not in the
 * loaded pages yet (new photos come first, so they land on page 1) and the
 * time is not up.
 */
export function isAwaitingUploads(
  pending: PendingUploads | null,
  pages: PublicLibraryPage[] | undefined,
  now = Date.now()
): boolean {
  if (pending === null || now >= pending.until) return false;
  const listed = new Set(
    (pages ?? []).flatMap((p) => p.images.filter((i) => i.media_type === "photo").map((i) => i.uuid))
  );
  return pending.uuids.some((uuid) => !listed.has(uuid));
}

/**
 * refetchInterval of the public gallery: false when nothing is awaited, else
 * PENDING_UPLOAD_POLL_MS per loaded page. A refetch reloads every loaded page,
 * so this keeps the poll at ~20 requests per minute however far the visitor
 * has scrolled (the public library route allows 30 per minute).
 */
export function pendingUploadPollInterval(
  pending: PendingUploads | null,
  pages: PublicLibraryPage[] | undefined,
  now = Date.now()
): number | false {
  if (!isAwaitingUploads(pending, pages, now)) return false;
  return PENDING_UPLOAD_POLL_MS * Math.max(1, pages?.length ?? 0);
}
