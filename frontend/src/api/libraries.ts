// libraries.ts — all communication with the backend libraries API

import { tokenStore } from "./auth";

export interface Library {
  id: number;
  uuid: string;
  name: string;
  created_at: string;
  archived_at: string | null;
  finished_at: string | null;
  use_original_as_preview: boolean;
  download_enabled: boolean;
  is_private: boolean;
  public_upload_enabled: boolean;
  has_password: boolean;
  watermark_gcs_key: string | null;
  watermark_scale: number | null;
  watermark_position: string | null;
  cover_url: string | null;
  watermark_run: WatermarkRun | null;
}

/** Progress of the last "apply watermark" run (null before the first one). */
export interface WatermarkRun {
  total: number;
  done: number;
  failed: number;
  active: boolean;
}

interface LibraryPage {
  libraries: Library[];
  total: number;
  page: number;
  page_size: number;
  has_more: boolean;
  max_libraries: number | null;
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const token = tokenStore.get();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string>),
  };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(path, { ...init, headers });

  const contentType = res.headers.get("content-type") ?? "";
  const data = contentType.includes("application/json") ? await res.json() : null;

  if (!res.ok) {
    const err = new Error(
      (data as { error?: string } | null)?.error ?? `Request failed (${res.status})`
    );
    (err as any).status = res.status;
    (err as any).data = data;
    throw err;
  }
  return data as T;
}

export const librariesApi = {
  list: (page = 1, pageSize = 20) =>
    apiFetch<LibraryPage>(`/api/v1/libraries?page=${page}&page_size=${pageSize}`),

  getByUuid: (uuid: string) =>
    apiFetch<Library>(`/api/v1/libraries/uuid/${uuid}`),

  create: (name: string) =>
    apiFetch<Library>("/api/v1/libraries", {
      method: "POST",
      body: JSON.stringify({ name }),
    }),

  rename: (id: number, name: string) =>
    apiFetch<Library>(`/api/v1/libraries/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ name }),
    }),

  update: (id: number, patch: {
    name?: string;
    use_original_as_preview?: boolean;
    download_enabled?: boolean;
    is_private?: boolean;
    public_upload_enabled?: boolean;
    password?: string | null;
    watermark_scale?: number;
    watermark_position?: string;
  }) =>
    apiFetch<Library>(`/api/v1/libraries/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),

  delete: (id: number) =>
    apiFetch<void>(`/api/v1/libraries/${id}`, { method: "DELETE" }),

  uploadWatermark: (id: number, file: File): Promise<Library> => {
    const token = tokenStore.get();
    const formData = new FormData();
    formData.append("file", file);
    return fetch(`/api/v1/libraries/${id}/watermark`, {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: formData,
    }).then(async (res) => {
      const data = res.headers.get("content-type")?.includes("application/json")
        ? await res.json()
        : null;
      if (!res.ok) {
        throw new Error((data as { error?: string } | null)?.error ?? `Request failed (${res.status})`);
      }
      return data as Library;
    });
  },

  deleteWatermark: (id: number) =>
    apiFetch<Library>(`/api/v1/libraries/${id}/watermark`, { method: "DELETE" }),

  /** Starts a background run; a run that is already active comes back as a 409 error
   *  whose `data.watermark_run` holds its progress. */
  applyWatermark: (id: number) =>
    apiFetch<{ watermark_run: WatermarkRun }>(
      `/api/v1/libraries/${id}/watermark/apply`,
      { method: "POST" }
    ),

  fetchWatermarkPreview: (
    id: number,
    scale: number,
    position: string,
    logoVersion: string
  ): Promise<string> => {
    const token = tokenStore.get();
    // v changes with every logo upload, so the browser cache never serves an old logo
    const params = new URLSearchParams({ scale: String(scale), position, v: logoVersion });
    return fetch(`/api/v1/libraries/${id}/watermark/preview?${params}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    }).then(async (res) => {
      if (!res.ok) {
        const data = res.headers.get("content-type")?.includes("application/json")
          ? await res.json()
          : null;
        throw new Error((data as { error?: string } | null)?.error ?? `Request failed (${res.status})`);
      }
      const blob = await res.blob();
      return URL.createObjectURL(blob);
    });
  },
};
