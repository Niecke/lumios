// Hands one photo to the system share sheet ("Save to Photos"). fetch and navigator
// are passed in so the node test runner can exercise this without a browser.

export type ShareResult = "shared" | "cancelled" | "failed";

interface ShareNavigator {
  share?: (data: { files: File[] }) => Promise<void>;
  canShare?: (data: { files: File[] }) => boolean;
}

const EXTENSIONS: Record<string, string[]> = {
  "image/jpeg": ["jpg", "jpeg"],
  "image/png": ["png"],
  "image/webp": ["webp"],
};

/**
 * Makes the extension match the real type: a preview is always JPEG, while the
 * original file name may end in .png or .webp.
 */
export function shareFileName(filename: string, mimeType: string): string {
  const extensions = EXTENSIONS[mimeType];
  if (!extensions) return filename;
  const dot = filename.lastIndexOf(".");
  const current = dot > 0 ? filename.slice(dot + 1).toLowerCase() : "";
  if (extensions.includes(current)) return filename;
  return `${dot > 0 ? filename.slice(0, dot) : filename}.${extensions[0]}`;
}

export async function fetchPhotoFile(
  fetchFn: typeof fetch,
  url: string,
  filename: string,
  signal?: AbortSignal
): Promise<File> {
  // no-store: a copy cached by an earlier plain download has no CORS headers.
  const res = await fetchFn(url, { signal, cache: "no-store", credentials: "omit" });
  if (!res.ok) throw new Error(`Photo request failed (${res.status})`);
  const blob = await res.blob();
  return new File([blob], shareFileName(filename, blob.type), { type: blob.type });
}

export function canShareFile(nav: ShareNavigator, file: File): boolean {
  try {
    return typeof nav.share === "function" && nav.canShare?.({ files: [file] }) === true;
  } catch {
    return false;
  }
}

/** Call directly from the click handler: share() needs a fresh user gesture. */
export async function sharePhotoFile(nav: ShareNavigator, file: File): Promise<ShareResult> {
  try {
    // Files only: with a title or URL, iOS offers to share text instead of saving.
    await nav.share!({ files: [file] });
    return "shared";
  } catch (err) {
    return (err as { name?: string } | null)?.name === "AbortError" ? "cancelled" : "failed";
  }
}
