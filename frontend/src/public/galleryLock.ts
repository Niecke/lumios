// A password-protected gallery answers 401 with this code until it is unlocked
// (again after a password change). Framework-free so the node test runner can
// import it.

export function isGalleryLocked(error: unknown): boolean {
  return (error as { code?: unknown } | null | undefined)?.code === "gallery_password_required";
}

/** `retry` of the public gallery query: a locked gallery shows the form at once. */
export function retryPublicLibrary(failureCount: number, error: unknown): boolean {
  return !isGalleryLocked(error) && failureCount < 3; // 3: TanStack Query's default
}
