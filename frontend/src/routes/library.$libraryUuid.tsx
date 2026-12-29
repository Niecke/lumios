// library.$libraryUuid.tsx — library detail page
//
// Authenticated photographers see the full management view (upload, delete, share).
// Unauthenticated visitors see a read-only public gallery.

import { createFileRoute, Link } from "@tanstack/react-router";
import { useQuery, useInfiniteQuery, useQueryClient, useMutation, type InfiniteData } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { authApi } from "../api/auth";
import { displayErrorMessage, isKnownApiError, type DisplayError } from "../api/errors";
import { formatBytes } from "../i18n";
import { LanguageSwitcher } from "../components/LanguageSwitcher";
import { librariesApi, type WatermarkRun } from "../api/libraries";
import { imagesApi, type Image, type ImagePage } from "../api/images";
import { isMediaProcessing } from "../uploads/photoPreview";
import { dedupeMedia } from "../uploads/appendMedia";
import { publicApi, type PublicImage, type PublicLibraryPage } from "../api/public";
import { setItemState } from "../public/customerState.ts";
import { isGalleryLocked, retryPublicLibrary } from "../public/galleryLock.ts";
import { GalleryPasswordForm } from "../components/GalleryPasswordForm";
import {
  pendingUploadPollInterval,
  addPendingUploads,
  type PendingUploads,
} from "../public/pendingUploads.ts";
import { videosApi } from "../api/videos";
import { isVideoFile, uploadStatusIcon, type UploadItem } from "../uploads/uploadStore.ts";
import { useUploadStore } from "../uploads/UploadContext.tsx";
import { AppBar } from "../components/AppBar";
import { PhotoDownloadDialog, ZipDownloadDialog } from "../components/DownloadDialog";
import { InAppBrowserHint } from "../components/InAppBrowserHint";
import { currentBrowserEnv } from "../public/browserEnv.ts";
import { InfiniteScrollSentinel } from "../components/InfiniteScrollSentinel";

export const Route = createFileRoute("/library/$libraryUuid")({
  beforeLoad: async () => {
    try {
      const user = await authApi.me();
      return { user, isAuthenticated: true as const };
    } catch {
      return { user: null, isAuthenticated: false as const };
    }
  },
  component: LibraryPage,
});

// ── Helpers ────────────────────────────────────────────────────────────────────

const ACCEPTED_TYPES = new Set([
  "image/jpeg", "image/png", "image/webp", "image/jpg", "image/x-png",
  "video/mp4", "video/quicktime", "video/webm", "video/x-m4v",
]);
const ACCEPTED_EXTS = new Set(["jpg", "jpeg", "png", "webp", "mp4", "mov", "webm", "m4v"]);

function filterFiles(files: FileList | File[]): File[] {
  return Array.from(files).filter((f) => {
    if (ACCEPTED_TYPES.has(f.type)) return true;
    const ext = f.name.split(".").pop()?.toLowerCase() ?? "";
    return ACCEPTED_EXTS.has(ext);
  });
}

// ── Image tile (authenticated) ────────────────────────────────────────────────

interface ImageTileProps {
  image: Image;
  libraryId: number;
  onDeleted: () => void;
  onView: () => void;
}

function ImageTile({ image, libraryId, onDeleted, onView }: ImageTileProps) {
  const { t, i18n } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);

  async function handleDelete() {
    setDeleting(true);
    try {
      if (image.media_type === "video") {
        await videosApi.delete(libraryId, image.id);
      } else {
        await imagesApi.delete(libraryId, image.id);
      }
      onDeleted();
    } finally {
      setDeleting(false);
    }
  }

  const isLiked = image.customer_state === "liked";
  const isVideo = image.media_type === "video";
  // Videos and photos show a placeholder until the worker has built the thumbnail;
  // never an <img> without a source.
  const isProcessing = isVideo
    ? image.processing_status !== "ready"
    : image.processing_status !== undefined && image.processing_status !== "ready";
  // Rejected by the upload check: the file is hidden from customers and only
  // the reason is shown here (the photographer can delete it).
  const isRejected = image.scan_status === "rejected";
  const rejectedReason = isRejected
    ? t(`media.rejected.${image.scan_reason ?? "unknown"}`)
    : null;

  return (
    <div className="photo-tile">
      {isLiked && (
        <div className="photo-tile__liked-badge" title={t("library.likedByCustomer")}>
          <span className="material-icons">favorite</span>
        </div>
      )}
      {image.is_external && (
        <div className="photo-tile__external-badge">
          <span className="material-icons">cloud_upload</span>
        </div>
      )}
      {isVideo && !isProcessing && (
        <div className="photo-tile__play-badge">
          <span className="material-icons">play_circle</span>
        </div>
      )}
      {isVideo && image.hevc_warning && (
        <div className="photo-tile__hevc-badge" title={t("library.hevcTile")}>
          <span className="material-icons">warning</span>
        </div>
      )}
      {isProcessing ? (
        <div
          className="photo-tile__img photo-tile__img--processing"
          // A photo without its preview has nothing to show in the lightbox
          onClick={isVideo ? onView : undefined}
          style={{ cursor: "default", display: "flex", alignItems: "center", justifyContent: "center", background: "var(--clr-surface-var)" }}
        >
          {isRejected ? (
            <div
              className="photo-tile__rejected"
              role="note"
              title={`${t("media.rejected.title")}: ${rejectedReason}`}
              style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 4, padding: 8, textAlign: "center", fontSize: 12, color: "var(--clr-error)" }}
            >
              <span className="material-icons" style={{ fontSize: 36 }}>report</span>
              <strong>{t("media.rejected.title")}</strong>
              <span>{rejectedReason}</span>
            </div>
          ) : (
            <span className="material-icons" style={{ fontSize: 36, color: "var(--clr-on-surface-var)", animation: image.processing_status === "failed" ? undefined : "spin 1.5s linear infinite" }}>
              {image.processing_status === "failed" ? "error_outline" : "hourglass_top"}
            </span>
          )}
        </div>
      ) : (
        <img
          src={image.thumb_url ?? image.original_url ?? undefined}
          alt={image.filename}
          className="photo-tile__img"
          loading="lazy"
          onClick={onView}
          style={{ cursor: "pointer" }}
        />
      )}
      <div className="photo-tile__overlay">
        {confirming ? (
          <div className="photo-tile__confirm">
            <span>{t("library.deleteQuestion")}</span>
            <button
              className="icon-btn icon-btn--danger"
              onClick={handleDelete}
              disabled={deleting}
              title={t("library.confirmDelete")}
            >
              <span className="material-icons">check</span>
            </button>
            <button
              className="icon-btn"
              onClick={() => setConfirming(false)}
              title={t("common.cancel")}
            >
              <span className="material-icons">close</span>
            </button>
          </div>
        ) : (
          <button
            className="icon-btn icon-btn--danger photo-tile__delete"
            onClick={() => setConfirming(true)}
            title={t("library.deleteMedia")}
          >
            <span className="material-icons">delete</span>
          </button>
        )}
      </div>
      <div className="photo-tile__meta">
        {image.width && image.height
          ? `${image.width}×${image.height}`
          : image.filename}{" "}
        · {formatBytes(image.size, i18n.language)}
      </div>
    </div>
  );
}

// ── Lightbox (authenticated — original + preview) ────────────────────────────

function Lightbox({ image, onClose }: { image: Image; onClose: () => void }) {
  const { t } = useTranslation();
  const isVideo = image.media_type === "video";
  return (
    <div className="lightbox" onClick={onClose}>
      <button className="lightbox__close" onClick={onClose} title={t("common.close")}>
        <span className="material-icons">close</span>
      </button>
      <div className="lightbox__pair" onClick={(e) => e.stopPropagation()}>
        {isVideo ? (
          <div className="lightbox__side" style={{ flex: 1 }}>
            {image.hevc_warning && (
              <p className="lightbox__label" style={{ color: "var(--clr-warning-on-dark)" }}>
                ⚠ {t("library.hevcOwner")}
              </p>
            )}
            <video
              src={image.original_url ?? undefined}
              controls
              playsInline
              preload="metadata"
              className="lightbox__img"
              style={{ maxHeight: "80vh" }}
            />
          </div>
        ) : (
          <>
            <div className="lightbox__side">
              <p className="lightbox__label">{t("library.original")}</p>
              <img
                src={image.original_url ?? undefined}
                alt={t("library.originalAlt", { name: image.filename })}
                className="lightbox__img"
              />
            </div>
            <div className="lightbox__side">
              <p className="lightbox__label">{t("library.preview")}</p>
              <img
                src={image.preview_url ?? undefined}
                alt={t("library.previewAlt", { name: image.filename })}
                className="lightbox__img"
              />
            </div>
          </>
        )}
      </div>
    </div>
  );
}

// ── Lightbox (public — preview only) ─────────────────────────────────────────

interface PublicLightboxProps {
  images: PublicImage[];
  currentIndex: number;
  onClose: () => void;
  onNavigate: (index: number) => void;
  onToggleLike: (img: PublicImage) => void;
  likeError: string | null;
  hasNextPage: boolean;
  isFetchingNextPage: boolean;
  fetchNextPage: () => void;
}

function PublicLightbox({
  images,
  currentIndex,
  onClose,
  onNavigate,
  onToggleLike,
  likeError,
  hasNextPage,
  isFetchingNextPage,
  fetchNextPage,
}: PublicLightboxProps) {
  const { t } = useTranslation();
  const image = images[currentIndex];
  const hasPrev = currentIndex > 0;
  const hasNext = currentIndex < images.length - 1;

  const goPrev = useCallback(() => {
    if (hasPrev) onNavigate(currentIndex - 1);
  }, [hasPrev, currentIndex, onNavigate]);

  const goNext = useCallback(() => {
    if (hasNext) onNavigate(currentIndex + 1);
  }, [hasNext, currentIndex, onNavigate]);

  // Keyboard navigation
  useEffect(() => {
    function handleKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
      else if (e.key === "ArrowLeft") goPrev();
      else if (e.key === "ArrowRight") goNext();
    }
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [onClose, goPrev, goNext]);

  // Auto-fetch next page when nearing the end
  useEffect(() => {
    if (currentIndex >= images.length - 2 && hasNextPage && !isFetchingNextPage) {
      fetchNextPage();
    }
  }, [currentIndex, images.length, hasNextPage, isFetchingNextPage, fetchNextPage]);

  if (!image) return null;

  const isLiked = image.customer_state === "liked";
  const isVideo = image.media_type === "video";

  return (
    <div className="lightbox" onClick={onClose}>
      <button className="lightbox__close" onClick={onClose} title={t("common.close")}>
        <span className="material-icons">close</span>
      </button>

      {hasPrev && (
        <button
          className="lightbox__nav lightbox__nav--prev"
          onClick={(e) => { e.stopPropagation(); goPrev(); }}
          title={t("library.previous")}
        >
          <span className="material-icons">chevron_left</span>
        </button>
      )}

      <div className="lightbox__content" onClick={(e) => e.stopPropagation()}>
        {isVideo ? (
          <>
            {image.hevc_warning && (
              <p style={{ color: "var(--clr-warning-on-dark)", marginBottom: "0.5rem", fontSize: "0.85rem" }}>
                ⚠ {t("library.hevcPublic")}
              </p>
            )}
            <video
              src={image.preview_url ?? undefined}
              controls
              playsInline
              preload="metadata"
              className="lightbox__img"
              style={{ maxHeight: "80vh" }}
            />
          </>
        ) : (
          <img
            src={image.preview_url ?? undefined}
            alt={image.filename}
            className="lightbox__img"
          />
        )}
      </div>

      {hasNext ? (
        <button
          className="lightbox__nav lightbox__nav--next"
          onClick={(e) => { e.stopPropagation(); goNext(); }}
          title={t("library.next")}
        >
          <span className="material-icons">chevron_right</span>
        </button>
      ) : isFetchingNextPage ? (
        <div className="lightbox__nav lightbox__nav--next lightbox__nav--loading">
          <span className="material-icons lightbox__spinner">refresh</span>
        </div>
      ) : null}

      {likeError && (
        <div className="alert alert--error lightbox__alert" role="alert" onClick={(e) => e.stopPropagation()}>
          {likeError}
        </div>
      )}

      <button
        className={`lightbox__like ${isLiked ? "lightbox__like--active" : ""}`}
        onClick={(e) => { e.stopPropagation(); onToggleLike(image); }}
        title={isLiked ? t("library.removeLike") : t("library.like")}
      >
        <span className="material-icons">
          {isLiked ? "favorite" : "favorite_border"}
        </span>
      </button>
    </div>
  );
}

// ── Drop zone ─────────────────────────────────────────────────────────────────

interface DropZoneProps {
  onFiles: (files: File[]) => void;
  compact?: boolean;
}

function DropZone({ onFiles, compact = false }: DropZoneProps) {
  const { t } = useTranslation();
  const [dragging, setDragging] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const handleDrop = useCallback(
    (e: React.DragEvent) => {
      e.preventDefault();
      setDragging(false);
      const files = filterFiles(e.dataTransfer.files);
      if (files.length) onFiles(files);
    },
    [onFiles]
  );

  const handleChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = filterFiles(e.target.files ?? []);
    if (files.length) onFiles(files);
    e.target.value = "";
  };

  return (
    <div
      className={`drop-zone ${dragging ? "drop-zone--active" : ""} ${compact ? "drop-zone--compact" : ""}`}
      onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
      onDragLeave={() => setDragging(false)}
      onDrop={handleDrop}
      onClick={() => inputRef.current?.click()}
    >
      <input
        ref={inputRef}
        type="file"
        accept="image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/webm,video/x-m4v"
        multiple
        style={{ display: "none" }}
        onChange={handleChange}
      />
      <span className="material-icons drop-zone__icon">cloud_upload</span>
      {!compact && (
        <>
          <p className="drop-zone__title">{t("library.dropTitle")}</p>
          <p className="drop-zone__hint">{t("library.dropHint")}</p>
        </>
      )}
      {compact && <p className="drop-zone__hint">{t("library.dropCompact")}</p>}
    </div>
  );
}

// ── Upload progress list ──────────────────────────────────────────────────────

function UploadQueue({ items }: { items: UploadItem[] }) {
  const { t } = useTranslation();
  const active = items.filter((i) => i.status !== "done");
  if (!active.length) return null;

  return (
    <div className="upload-queue">
      {active.map((item) => (
        <div key={item.id} className={`upload-item upload-item--${item.status}`}>
          <span className="material-icons upload-item__icon">
            {uploadStatusIcon(item.status)}
          </span>
          <span className="upload-item__name">{item.file.name}</span>
          {item.status === "uploading" && item.progress !== undefined && (
            <span className="upload-item__progress">{item.progress}%</span>
          )}
          {item.status === "processing" && (
            <span className="upload-item__progress">{t("library.processing")}</span>
          )}
          {item.status === "error" && item.error && (
            <span className="upload-item__error">{displayErrorMessage(item.error, t)}</span>
          )}
        </div>
      ))}
    </div>
  );
}

// ── Share dialog ──────────────────────────────────────────────────────────────

function ShareDialog({ hasPassword, onClose }: { hasPassword: boolean; onClose: () => void }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const shareUrl = window.location.href;

  async function copyToClipboard() {
    await navigator.clipboard.writeText(shareUrl);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  return (
    <div className="dialog-overlay" onClick={onClose}>
      <div className="dialog" onClick={(e) => e.stopPropagation()}>
        <h2>{t("library.shareTitle")}</h2>
        <p style={{ marginBottom: "0.75rem", color: "var(--clr-on-surface-var)" }}>
          {hasPassword ? t("library.shareTextPassword") : t("library.shareText")}
        </p>
        <input
          type="text"
          readOnly
          value={shareUrl}
          className="share-dialog__url"
          onFocus={(e) => e.target.select()}
        />
        <div className="dialog__actions">
          <a className="btn btn-outlined" href={shareUrl} target="_blank" rel="noopener noreferrer">
            <span className="material-icons" style={{ fontSize: 18 }}>open_in_new</span>
            {t("common.open")}
          </a>
          <button className="btn btn-contained" onClick={copyToClipboard}>
            <span className="material-icons" style={{ fontSize: 18 }}>
              {copied ? "check" : "content_copy"}
            </span>
            {copied ? t("library.copied") : t("common.copy")}
          </button>
          <button className="btn btn-text" onClick={onClose}>
            {t("common.close")}
          </button>
        </div>
      </div>
    </div>
  );
}

// ── Watermark settings ────────────────────────────────────────────────────────

const WATERMARK_POSITIONS = [
  { value: "top_left",     icon: "north_west" },
  { value: "top_right",    icon: "north_east" },
  { value: "center",       icon: "filter_center_focus" },
  { value: "bottom_left",  icon: "south_west" },
  { value: "bottom_right", icon: "south_east" },
];

function WatermarkSettings({
  library,
  onUpdate,
}: {
  library: {
    id: number;
    watermark_gcs_key: string | null;
    watermark_scale: number | null;
    watermark_position: string | null;
    watermark_run: WatermarkRun | null;
  };
  onUpdate: () => void;
}) {
  const { t } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<DisplayError | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [watermarkChanged, setWatermarkChanged] = useState(false);
  const [applying, setApplying] = useState(false);
  const [applyError, setApplyError] = useState<DisplayError | null>(null);
  const run = library.watermark_run;
  const runActive = run?.active ?? false;

  const initialScale = Math.round((library.watermark_scale ?? 0.2) * 100);
  const initialPosition = library.watermark_position ?? "bottom_right";
  const [pendingScale, setPendingScale] = useState(initialScale);
  const [pendingPosition, setPendingPosition] = useState(initialPosition);
  const [saving, setSaving] = useState(false);

  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<DisplayError | null>(null);
  const prevObjectUrl = useRef<string | null>(null);

  // Sync local state when library prop changes (e.g. after upload/save)
  useEffect(() => {
    setPendingScale(Math.round((library.watermark_scale ?? 0.2) * 100));
    setPendingPosition(library.watermark_position ?? "bottom_right");
  }, [library.watermark_scale, library.watermark_position]);

  // Fetch watermark preview whenever logo is set and pending params change (debounced)
  useEffect(() => {
    if (!library.watermark_gcs_key) {
      if (prevObjectUrl.current) {
        URL.revokeObjectURL(prevObjectUrl.current);
        prevObjectUrl.current = null;
      }
      setPreviewUrl(null);
      return;
    }
    setPreviewLoading(true);
    setPreviewError(null);
    const timer = setTimeout(() => {
      librariesApi
        .fetchWatermarkPreview(
          library.id,
          pendingScale / 100,
          pendingPosition,
          library.watermark_gcs_key ?? ""
        )
        .then((url) => {
          if (prevObjectUrl.current) URL.revokeObjectURL(prevObjectUrl.current);
          prevObjectUrl.current = url;
          setPreviewUrl(url);
          setPreviewLoading(false);
        })
        .catch((err) => {
          setPreviewError(err instanceof Error ? { error: err } : { key: "watermark.previewFailed" });
          setPreviewLoading(false);
        });
    }, 600);
    return () => clearTimeout(timer);
  }, [library.id, library.watermark_gcs_key, pendingScale, pendingPosition]);

  // Revoke object URL on unmount
  useEffect(() => {
    return () => {
      if (prevObjectUrl.current) URL.revokeObjectURL(prevObjectUrl.current);
    };
  }, []);

  async function handleLogoFile(file: File) {
    setUploadError(null);
    setUploading(true);
    try {
      await librariesApi.uploadWatermark(library.id, file);
      onUpdate();
      setWatermarkChanged(true);
    } catch (err) {
      setUploadError(err instanceof Error ? { error: err } : { key: "watermark.uploadFailed" });
    } finally {
      setUploading(false);
    }
  }

  async function handleRemove() {
    setDeleting(true);
    try {
      await librariesApi.deleteWatermark(library.id);
      onUpdate();
    } finally {
      setDeleting(false);
    }
  }

  async function handleSave() {
    setSaving(true);
    try {
      await librariesApi.update(library.id, {
        watermark_scale: pendingScale / 100,
        watermark_position: pendingPosition,
      });
      onUpdate();
      setWatermarkChanged(true);
    } finally {
      setSaving(false);
    }
  }

  async function handleApplyWatermark() {
    setApplying(true);
    setApplyError(null);
    try {
      // The run continues in the background; the library query shows its progress.
      await librariesApi.applyWatermark(library.id);
      setWatermarkChanged(false);
      onUpdate();
    } catch (err) {
      if ((err as { status?: number }).status === 409) {
        onUpdate(); // a run is already active: show its progress
      } else {
        setApplyError(err instanceof Error ? { error: err } : { key: "errors.unknown" });
      }
    } finally {
      setApplying(false);
    }
  }

  const hasLogo = Boolean(library.watermark_gcs_key);
  const isDirty =
    pendingScale !== Math.round((library.watermark_scale ?? 0.2) * 100) ||
    pendingPosition !== (library.watermark_position ?? "bottom_right");

  return (
    <div style={{ marginBottom: "0.5rem", background: "var(--clr-surface)", borderRadius: "var(--radius-sm)", border: "1px solid var(--clr-outline)", padding: "0.75rem 1rem" }}>
      <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", marginBottom: "0.75rem" }}>
        <span className="material-icons" style={{ fontSize: 20, color: "var(--clr-on-surface-var)" }}>branding_watermark</span>
        <span style={{ fontWeight: 500, fontSize: "0.9rem" }}>{t("watermark.title")}</span>
      </div>

      {/* Logo upload row */}
      <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap", marginBottom: "0.75rem" }}>
        {hasLogo && (
          <span style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)" }}>{t("watermark.logoSet")}</span>
        )}
        <button
          className="btn btn-outlined"
          style={{ fontSize: "0.8rem" }}
          onClick={() => fileInputRef.current?.click()}
          disabled={uploading}
        >
          <span className="material-icons" style={{ fontSize: 16 }}>upload</span>
          {uploading ? t("common.uploading") : hasLogo ? t("watermark.replace") : t("watermark.upload")}
        </button>
        {hasLogo && (
          <button
            className="btn btn-text"
            style={{ fontSize: "0.8rem", color: "var(--clr-error)" }}
            onClick={handleRemove}
            disabled={deleting}
          >
            <span className="material-icons" style={{ fontSize: 16 }}>delete</span>
            {deleting ? t("common.removing") : t("common.remove")}
          </button>
        )}
        <input
          ref={fileInputRef}
          type="file"
          accept="image/png"
          style={{ display: "none" }}
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) handleLogoFile(file);
            e.target.value = "";
          }}
        />
      </div>
      {uploadError && (
        <div className="alert alert--error" style={{ marginBottom: "0.5rem", fontSize: "0.8rem" }}>{displayErrorMessage(uploadError, t)}</div>
      )}

      {/* Scale slider */}
      <div style={{ marginBottom: "0.75rem" }}>
        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: "0.25rem" }}>
          <span style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)" }}>{t("watermark.size")}</span>
          <span style={{ fontSize: "0.8rem", fontWeight: 500 }}>{pendingScale}%</span>
        </div>
        <input
          type="range"
          min={5}
          max={50}
          step={1}
          value={pendingScale}
          onChange={(e) => setPendingScale(Number(e.target.value))}
          style={{ width: "100%", accentColor: "var(--clr-primary)" }}
        />
        <div style={{ display: "flex", justifyContent: "space-between", fontSize: "0.7rem", color: "var(--clr-on-surface-var)" }}>
          <span>5%</span>
          <span>50%</span>
        </div>
      </div>

      {/* Position picker */}
      <div style={{ marginBottom: "0.75rem" }}>
        <div style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)", marginBottom: "0.4rem" }}>{t("watermark.position")}</div>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(5, 2rem)", gap: "0.25rem" }}>
          {WATERMARK_POSITIONS.map(({ value, icon }) => (
            <button
              key={value}
              title={t(`watermark.positions.${value}`)}
              onClick={() => setPendingPosition(value)}
              className={`btn ${pendingPosition === value ? "btn-contained" : "btn-outlined"}`}
              style={{ padding: "0.25rem", minWidth: 0, width: "2rem", height: "2rem" }}
            >
              <span className="material-icons" style={{ fontSize: 16 }}>{icon}</span>
            </button>
          ))}
        </div>
      </div>

      {/* Save button */}
      {(isDirty || hasLogo) && (
        <button
          className="btn btn-contained"
          style={{ fontSize: "0.8rem", marginBottom: hasLogo ? "0.75rem" : 0 }}
          onClick={handleSave}
          disabled={saving || !isDirty}
        >
          {saving ? t("common.saving") : t("watermark.save")}
        </button>
      )}

      {/* Apply watermark to existing images */}
      {hasLogo && (
        <div style={{ marginBottom: "0.75rem" }}>
          <button
            className={`btn ${watermarkChanged ? "btn-contained" : "btn-outlined"}`}
            style={{ fontSize: "0.8rem" }}
            onClick={handleApplyWatermark}
            disabled={applying || runActive}
          >
            <span className="material-icons" style={{ fontSize: 16 }}>refresh</span>
            {applying || runActive ? t("watermark.updating") : t("watermark.updateExisting")}
          </button>
          {run && (
            <div style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)", marginTop: "0.4rem" }}>
              {runActive && <div>{t("watermark.runActive")}</div>}
              {t("watermark.runProgress", { done: run.done, total: run.total, failed: run.failed })}
            </div>
          )}
          {applyError && (
            <div className="alert alert--error" style={{ marginTop: "0.4rem", fontSize: "0.8rem" }}>{displayErrorMessage(applyError, t)}</div>
          )}
        </div>
      )}

      {/* Preview */}
      {hasLogo && (
        <div>
          <div style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)", marginBottom: "0.4rem" }}>{t("library.preview")}</div>
          <div style={{ position: "relative", background: "var(--clr-surface-var)", borderRadius: "var(--radius-sm)", minHeight: "6rem", maxHeight: "35vh", overflow: "hidden", display: "flex", alignItems: "center", justifyContent: "center" }}>
            {previewLoading && (
              <span className="material-icons" style={{ fontSize: 24, color: "var(--clr-on-surface-var)", animation: "spin 1s linear infinite" }}>hourglass_top</span>
            )}
            {!previewLoading && previewError && (
              <span style={{ fontSize: "0.8rem", color: "var(--clr-error)" }}>{displayErrorMessage(previewError, t)}</span>
            )}
            {!previewLoading && !previewError && previewUrl && (
              <img
                src={previewUrl}
                alt={t("watermark.previewAlt")}
                style={{ maxWidth: "100%", maxHeight: "35vh", borderRadius: "var(--radius-sm)", display: "block", objectFit: "contain" }}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}

// ── Gallery password settings ─────────────────────────────────────────────────

function GalleryPasswordSettings({
  library,
  onUpdate,
}: {
  library: { id: number; has_password: boolean };
  onUpdate: () => void;
}) {
  const { t } = useTranslation();
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<DisplayError | null>(null);

  async function save(value: string | null) {
    setError(null);
    setPending(true);
    try {
      await librariesApi.update(library.id, { password: value });
      setPassword("");
      onUpdate();
    } catch (err) {
      setError(err instanceof Error ? { error: err } : { key: "settings.passwordFailed" });
    } finally {
      setPending(false);
    }
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.5rem" }}>
      <div style={{ fontWeight: 500, fontSize: "0.9rem" }}>
        {library.has_password ? t("settings.passwordOn") : t("settings.passwordOff")}
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          save(password);
        }}
        style={{ display: "flex", flexWrap: "wrap", alignItems: "flex-end", gap: "0.5rem" }}
      >
        <div className="text-field" style={{ flex: "1 1 12rem" }}>
          <label htmlFor="settings-gallery-password">{t("settings.passwordNew")}</label>
          {/* Visible text: the photographer passes this password on to customers */}
          <input
            id="settings-gallery-password"
            type="text"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
        <button type="submit" className="btn btn-contained" disabled={pending || !password.trim()}>
          {t("common.save")}
        </button>
        {library.has_password && (
          <button type="button" className="btn btn-outlined" disabled={pending} onClick={() => save(null)}>
            {t("settings.passwordRemove")}
          </button>
        )}
      </form>
      {error && (
        <div className="alert alert--error" role="alert">{displayErrorMessage(error, t)}</div>
      )}
      <div style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)" }}>{t("settings.passwordHint")}</div>
    </div>
  );
}

// ── Library settings overlay ──────────────────────────────────────────────────

function LibrarySettingsOverlay({
  library,
  onUpdate,
  onClose,
  updateLibrary,
}: {
  library: { id: number; use_original_as_preview: boolean; download_enabled: boolean; is_private: boolean; public_upload_enabled: boolean; has_password: boolean; watermark_gcs_key: string | null; watermark_scale: number | null; watermark_position: string | null; watermark_run: WatermarkRun | null };
  onUpdate: () => void;
  onClose: () => void;
  updateLibrary: { mutate: (patch: { use_original_as_preview?: boolean; download_enabled?: boolean; is_private?: boolean; public_upload_enabled?: boolean }) => void; isPending: boolean };
}) {
  const { t } = useTranslation();
  return (
    <div className="dialog-overlay" onClick={onClose}>
      <div className="dialog dialog--settings" onClick={(e) => e.stopPropagation()}>
        <div className="dialog__header">
          <h2>{t("settings.title")}</h2>
          <button className="icon-btn" onClick={onClose} title={t("common.close")}>
            <span className="material-icons">close</span>
          </button>
        </div>

        <div className="settings-section-label">{t("settings.sharing")}</div>
        <div style={{ background: "var(--clr-background)", borderRadius: "var(--radius-sm)", border: "1px solid var(--clr-outline)", overflow: "hidden" }}>
          {[
            {
              icon: "photo_filter",
              label: t("settings.originalsLabel"),
              description: library.use_original_as_preview
                ? t("settings.originalsOn")
                : t("settings.originalsOff"),
              checked: library.use_original_as_preview,
              onChange: (v: boolean) => updateLibrary.mutate({ use_original_as_preview: v }),
            },
            {
              icon: "download",
              label: t("settings.downloadLabel"),
              description: library.download_enabled
                ? t("settings.downloadOn")
                : t("settings.downloadOff"),
              checked: library.download_enabled,
              onChange: (v: boolean) => updateLibrary.mutate({ download_enabled: v }),
            },
            {
              icon: "lock",
              label: t("settings.privateLabel"),
              description: library.is_private
                ? t("settings.privateOn")
                : t(library.has_password ? "settings.privateOffPassword" : "settings.privateOff"),
              checked: library.is_private,
              onChange: (v: boolean) => updateLibrary.mutate({ is_private: v }),
            },
            {
              icon: "cloud_upload",
              label: t("settings.uploadsLabel"),
              description: library.public_upload_enabled
                ? t("settings.uploadsOn")
                : t("settings.uploadsOff"),
              checked: library.public_upload_enabled,
              onChange: (v: boolean) => updateLibrary.mutate({ public_upload_enabled: v }),
            },
          ].map(({ icon, label, description, checked, onChange }, i, arr) => (
            <div
              key={label}
              style={{
                display: "flex", alignItems: "center", gap: "0.75rem",
                padding: "0.75rem 1rem",
                borderBottom: i < arr.length - 1 ? "1px solid var(--clr-outline)" : undefined,
              }}
            >
              <span className="material-icons" style={{ fontSize: 20, color: "var(--clr-on-surface-var)" }}>{icon}</span>
              <div>
                <div style={{ fontWeight: 500, fontSize: "0.9rem" }}>{label}</div>
                <div style={{ fontSize: "0.8rem", color: "var(--clr-on-surface-var)" }}>{description}</div>
              </div>
              <label style={{ marginLeft: "auto", display: "flex", alignItems: "center", cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(e) => onChange(e.target.checked)}
                  disabled={updateLibrary.isPending}
                  style={{ width: 18, height: 18, accentColor: "var(--clr-primary)", cursor: "pointer" }}
                />
              </label>
            </div>
          ))}
        </div>

        <div className="settings-section-label">{t("settings.passwordTitle")}</div>
        <GalleryPasswordSettings library={library} onUpdate={onUpdate} />

        <div className="settings-section-label">{t("watermark.title")}</div>
        <WatermarkSettings library={library} onUpdate={onUpdate} />
      </div>
    </div>
  );
}

// ── Router component — delegates to authenticated or public view ─────────────

function LibraryPage() {
  const { libraryUuid } = Route.useParams();
  const { user, isAuthenticated } = Route.useRouteContext() as {
    user: { email: string; name?: string; picture?: string } | null;
    isAuthenticated: boolean;
  };

  if (isAuthenticated && user) {
    return <AuthenticatedLibraryView libraryUuid={libraryUuid} user={user} />;
  }
  return <PublicLibraryView libraryUuid={libraryUuid} />;
}

// ── Authenticated view (full management) ─────────────────────────────────────

const POLL_MS = 3000;

function anyProcessing(pages: ImagePage[] | undefined): boolean {
  return pages?.some((p) => p.images.some(isMediaProcessing)) ?? false;
}

function AuthenticatedLibraryView({ libraryUuid, user }: { libraryUuid: string; user: { email: string; name?: string; picture?: string } }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const uploads = useUploadStore();
  const [viewImage, setViewImage] = useState<Image | null>(null);
  const [showShare, setShowShare] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [showLikedOnly, setShowLikedOnly] = useState(false);
  const [renamingLib, setRenamingLib] = useState(false);
  const [editLibName, setEditLibName] = useState("");

  const { data: library, error: libraryError, refetch: refetchLibrary } = useQuery({
    queryKey: ["library", libraryUuid],
    queryFn: () => librariesApi.getByUuid(libraryUuid),
    // A watermark run works in the background: follow its progress
    refetchInterval: (query) => (query.state.data?.watermark_run?.active ? POLL_MS : false),
  });
  // A language switched here is saved to the account only once the library is known
  // to be the photographer's own. While loading, and on a 404 (another
  // photographer's library, or a deleted one), it stays local. After any other
  // error (network, 5xx) the viewer is still in their own area, so it is saved.
  const libraryStatus = (libraryError as { status?: number } | null)?.status;
  const saveLanguage = library !== undefined || (libraryError != null && libraryStatus !== 404);

  const updateLibrary = useMutation({
    mutationFn: (patch: { name?: string; use_original_as_preview?: boolean; download_enabled?: boolean; is_private?: boolean; watermark_scale?: number; watermark_position?: string }) =>
      librariesApi.update(library!.id, patch),
    onSuccess: () => {
      refetchLibrary();
      queryClient.invalidateQueries({ queryKey: ["libraries"] });
    },
  });

  function startRenameLib() {
    setEditLibName(library?.name ?? "");
    setRenamingLib(true);
  }

  function submitRenameLib(e: { preventDefault(): void }) {
    e.preventDefault();
    const trimmed = editLibName.trim();
    if (!trimmed) return;
    updateLibrary.mutate({ name: trimmed }, { onSuccess: () => setRenamingLib(false) });
  }

  const libId = library?.id;

  const {
    data,
    isLoading,
    isError,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ["images", libId],
    queryFn: ({ pageParam = 1 }) => imagesApi.list(libId!, pageParam as number),
    initialPageParam: 1,
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.page + 1 : undefined),
    enabled: libId !== undefined,
    // Photos and videos still being processed by the workers switch to their
    // thumbnail without a reload.
    refetchInterval: (query) => (anyProcessing(query.state.data?.pages) ? POLL_MS : false),
  });

  // When a watermark run ends, load the rewritten previews.
  const runActive = library?.watermark_run?.active ?? false;
  const wasRunActive = useRef(runActive);
  useEffect(() => {
    if (wasRunActive.current && !runActive && libId !== undefined) {
      queryClient.invalidateQueries({ queryKey: ["images", libId] });
    }
    wasRunActive.current = runActive;
  }, [runActive, libId, queryClient]);

  function invalidate() {
    if (libId !== undefined) {
      queryClient.resetQueries({ queryKey: ["images", libId] });
    }
  }

  // Files dropped before the library query resolved: queued once it has, dropped
  // with a message if it failed.
  const [heldFiles, setHeldFiles] = useState<File[]>([]);
  const [heldFilesLost, setHeldFilesLost] = useState(false);

  useEffect(() => {
    if (heldFiles.length === 0) return;
    if (library) {
      uploads.addFiles(library.id, library.name, heldFiles);
      setHeldFiles([]);
    } else if (libraryError) {
      setHeldFiles([]);
      setHeldFilesLost(true);
    }
  }, [library, libraryError, heldFiles, uploads]);

  function handleFiles(files: File[]) {
    if (library) {
      uploads.addFiles(library.id, library.name, files);
    } else {
      setHeldFilesLost(false);
      setHeldFiles((prev) => [...prev, ...files]);
    }
  }

  const allImages = useMemo(() => dedupeMedia(data?.pages.flatMap((p) => p.images) ?? []), [data]);
  const hasImages = allImages.length > 0;
  const likedCount = useMemo(
    () => allImages.filter((img) => img.customer_state === "liked").length,
    [allImages]
  );
  const images = showLikedOnly
    ? allImages.filter((img) => img.customer_state === "liked")
    : allImages;
  const totalImages = data?.pages[0]?.total ?? 0;
  const maxImagesPerLibrary = data?.pages[0]?.max_images_per_library ?? null;

  return (
    <>
      <AppBar name={user.name} picture={user.picture} saveLanguage={saveLanguage} />

      <main className="page-content">
        <div className="page-header">
          <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
            <Link to="/" className="btn btn-text" style={{ padding: "0 0.5rem" }}>
              <span className="material-icons" style={{ fontSize: 20 }}>arrow_back</span>
            </Link>
            {renamingLib ? (
              <form onSubmit={submitRenameLib} style={{ display: "flex", alignItems: "center", gap: "0.25rem" }}>
                <input
                  type="text"
                  value={editLibName}
                  onChange={(e) => setEditLibName(e.target.value)}
                  maxLength={255}
                  autoFocus
                  disabled={updateLibrary.isPending}
                  style={{ fontSize: "1.25rem", fontWeight: 600, padding: "0.2rem 0.4rem", borderRadius: "var(--radius-sm)", border: "1px solid var(--clr-outline)" }}
                />
                <button type="submit" className="icon-btn" disabled={!editLibName.trim() || updateLibrary.isPending} title={t("common.save")}>
                  <span className="material-icons">check</span>
                </button>
                <button type="button" className="icon-btn" onClick={() => setRenamingLib(false)} title={t("common.cancel")}>
                  <span className="material-icons">close</span>
                </button>
              </form>
            ) : (
              <>
                <h1>{library?.name ?? t("library.fallbackName")}</h1>
                {library && (
                  <button className="icon-btn" onClick={startRenameLib} title={t("library.renameLibrary")}>
                    <span className="material-icons" style={{ fontSize: 18 }}>edit</span>
                  </button>
                )}
              </>
            )}
            {library?.finished_at && (
              <span className="reviewed-chip">
                <span className="material-icons">check_circle</span>
                {t("libraries.reviewed")}
              </span>
            )}
          </div>

          <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
            {(likedCount > 0 || showLikedOnly) && (
              <button
                className={`btn ${showLikedOnly ? "btn-tonal" : "btn-outlined"}`}
                onClick={() => setShowLikedOnly((v) => !v)}
              >
                <span className="material-icons" style={{ fontSize: 18, color: showLikedOnly ? "var(--clr-error)" : undefined }}>favorite</span>
                {likedCount}
              </button>
            )}
            <button className="btn btn-outlined" onClick={() => setShowShare(true)}>
              <span className="material-icons">share</span>
              {t("library.share")}
            </button>
            <button className="btn btn-outlined" onClick={() => setShowSettings(true)} title={t("settings.title")}>
              <span className="material-icons">settings</span>
            </button>
            {hasImages && (
              <button className="btn btn-contained" onClick={() => fileInputRef.current?.click()}>
                <span className="material-icons">add_photo_alternate</span>
                {t("library.addMedia")}
              </button>
            )}
          </div>
        </div>


        {data && (
          <p className="library-count-hint">
            {t("library.mediaCount", { total: totalImages, max: maxImagesPerLibrary ?? "\u221e" })}
          </p>
        )}

        <input
          ref={fileInputRef}
          type="file"
          accept="image/jpeg,image/png,image/webp,video/mp4,video/quicktime,video/webm,video/x-m4v"
          multiple
          style={{ display: "none" }}
          onChange={(e) => {
            const files = filterFiles(e.target.files ?? []);
            if (files.length) handleFiles(files);
            e.target.value = "";
          }}
        />

        {isLoading && (
          <div className="photo-grid">
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <div key={i} className="skeleton photo-tile photo-tile--skeleton" />
            ))}
          </div>
        )}

        {isError && (
          <div className="alert alert--error">{t("library.loadFailed")}</div>
        )}

        {heldFilesLost && (
          <div className="alert alert--error">{t("library.uploadNotQueued")}</div>
        )}

        {!isLoading && !isError && !hasImages && (
          <DropZone onFiles={handleFiles} />
        )}

        {!isLoading && !isError && hasImages && (
          <DropZone onFiles={handleFiles} compact />
        )}

        {hasImages && libId !== undefined && images.length > 0 && (
          <div className="photo-grid">
            {images.map((img) => (
              <ImageTile
                key={img.id}
                image={img}
                libraryId={libId}
                onDeleted={invalidate}
                onView={() => setViewImage(img)}
              />
            ))}
          </div>
        )}

        {!showLikedOnly && (
          <InfiniteScrollSentinel
            hasNextPage={hasNextPage}
            isFetchingNextPage={isFetchingNextPage}
            fetchNextPage={fetchNextPage}
          />
        )}

        {hasImages && showLikedOnly && images.length === 0 && (
          <div className="empty-state">
            <span className="material-icons">favorite_border</span>
            <p>{t("library.noLiked")}</p>
          </div>
        )}

        {viewImage && (
          <Lightbox image={viewImage} onClose={() => setViewImage(null)} />
        )}
      </main>

      {showShare && (
        <ShareDialog hasPassword={library?.has_password ?? false} onClose={() => setShowShare(false)} />
      )}
      {showSettings && library && (
        <LibrarySettingsOverlay
          library={library}
          onUpdate={() => {
            refetchLibrary();
            queryClient.invalidateQueries({ queryKey: ["libraries"] });
          }}
          onClose={() => setShowSettings(false)}
          updateLibrary={updateLibrary}
        />
      )}
    </>
  );
}

// ── Public view (read-only gallery) ──────────────────────────────────────────

/** Identity of a gallery item (a photo and a video never share a key). */
function mediaKey(item: { media_type: string; uuid: string }): string {
  return `${item.media_type}:${item.uuid}`;
}

function PublicLibraryView({ libraryUuid }: { libraryUuid: string }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  // The open lightbox item, by identity: photos that become ready during the
  // post-upload poll are inserted at the top, which would shift an index.
  const [viewKey, setViewKey] = useState<string | null>(null);
  const lastViewIndex = useRef(0);
  const [showLikedOnly, setShowLikedOnly] = useState(false);
  // On phones the download controls open a helper dialog; desktop keeps the plain links.
  const [{ platform, inApp }] = useState(currentBrowserEnv);
  const [savePhoto, setSavePhoto] = useState<(PublicImage & { download_url: string }) | null>(null);
  const [showZipHelp, setShowZipHelp] = useState(false);
  const closeSavePhoto = useCallback(() => setSavePhoto(null), []);
  const closeZipHelp = useCallback(() => setShowZipHelp(false), []);
  const zipUrl = `/api/v1/public/libraries/${libraryUuid}/download`;
  const [finishError, setFinishError] = useState<DisplayError | null>(null);
  const [likeError, setLikeError] = useState<DisplayError | null>(null);
  const [finishing, setFinishing] = useState(false);
  const [publicQueue, setPublicQueue] = useState<UploadItem[]>([]);
  // Photos this visitor uploaded that the worker has not finished yet: the public
  // list only holds ready photos, so the gallery polls until they appear.
  const [pendingUploads, setPendingUploads] = useState<PendingUploads | null>(null);
  // Read by the query function: while photos are awaited, a refetch is the poll.
  const pendingUploadsRef = useRef<PendingUploads | null>(null);
  useEffect(() => {
    pendingUploadsRef.current = pendingUploads;
  }, [pendingUploads]);

  const {
    data,
    error,
    isLoading,
    isError,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery({
    queryKey: ["public-library", libraryUuid],
    queryFn: ({ pageParam = 1 }) => {
      const pending = pendingUploadsRef.current;
      const poll = pending !== null && Date.now() < pending.until;
      return publicApi.getLibrary(libraryUuid, pageParam as number, undefined, poll);
    },
    initialPageParam: 1,
    getNextPageParam: (lastPage) => (lastPage.has_more ? lastPage.page + 1 : undefined),
    refetchInterval: (query) =>
      isGalleryLocked(query.state.error)
        ? false
        : pendingUploadPollInterval(pendingUploads, query.state.data?.pages),
    retry: retryPublicLibrary,
    // A refetch of a locked gallery without data would replace the password form
    // by the skeleton, and lose what was typed, e.g. after switching to the chat
    // to copy the password.
    refetchOnWindowFocus: (query) => !isGalleryLocked(query.state.error),
    refetchOnReconnect: (query) => !isGalleryLocked(query.state.error),
  });
  const locked = isGalleryLocked(error);

  function handleUnlocked() {
    setViewKey(null);
    // A download dialog open when the gallery locked holds an outdated URL
    setSavePhoto(null);
    setShowZipHelp(false);
    setLikeError(null);
    setFinishError(null);
    queryClient.resetQueries({ queryKey: ["public-library", libraryUuid] });
  }

  const allImages = data?.pages.flatMap((p) => p.images) ?? [];
  const library = data?.pages[0]?.library;

  const likedCount = useMemo(
    () => allImages.filter((img) => img.customer_state === "liked").length,
    [allImages]
  );

  const isFinished = library?.finished_at != null;

  const visibleImages = useMemo(
    () => showLikedOnly
      ? allImages.filter((img) => img.customer_state === "liked")
      : allImages,
    [allImages, showLikedOnly]
  );

  const foundViewIndex =
    viewKey === null ? -1 : visibleImages.findIndex((img) => mediaKey(img) === viewKey);
  // When the open item leaves the list (e.g. un-liking in "liked only" mode), show
  // the item now at its last position, clamped to the end.
  const viewImageIndex =
    viewKey === null || visibleImages.length === 0
      ? null
      : foundViewIndex >= 0
        ? foundViewIndex
        : Math.min(lastViewIndex.current, visibleImages.length - 1);

  useEffect(() => {
    if (viewKey === null) return;
    if (foundViewIndex >= 0) {
      lastViewIndex.current = foundViewIndex;
      return;
    }
    setViewKey(viewImageIndex === null ? null : mediaKey(visibleImages[viewImageIndex]));
  }, [viewKey, foundViewIndex, viewImageIndex, visibleImages]);

  const setViewImageIndex = useCallback(
    (index: number | null) => {
      const item = index === null ? undefined : visibleImages[index];
      if (index !== null) lastViewIndex.current = index;
      setViewKey(item ? mediaKey(item) : null);
    },
    [visibleImages]
  );

  // Items with a PATCH in flight: a second click waits for the first to settle,
  // so two opposite requests can never land on the server in the wrong order.
  const likesInFlight = useRef(new Set<string>());

  // Optimistic: flip only this item in the cache, no refetch of the loaded pages (#661).
  // A failed request restores this item alone, so likes on other items stay.
  async function toggleLike(img: PublicImage) {
    const itemKey = `${img.media_type}:${img.uuid}`;
    if (likesInFlight.current.has(itemKey)) return;
    likesInFlight.current.add(itemKey);
    const queryKey = ["public-library", libraryUuid];
    const prevState = img.customer_state;
    const newState = prevState === "liked" ? "none" : "liked";
    function setState(state: string) {
      // Writing to the cache clears the query error and would hide the password form
      if (isGalleryLocked(queryClient.getQueryState(queryKey)?.error)) return;
      queryClient.setQueryData<InfiniteData<PublicLibraryPage, number>>(queryKey, (d) =>
        setItemState(d, img.media_type, img.uuid, state)
      );
    }
    // A fetch in flight writes back the pages it read when it started, which would
    // overwrite our cache write. Cancel it; returns true when it was a full refetch
    // (upload batch, finish, focus), which must run again once the PATCH settled.
    // A cancelled next-page fetch restarts by itself (sentinel / lightbox re-arm).
    async function cancelFetch(): Promise<boolean> {
      const state = queryClient.getQueryState(queryKey);
      if (state?.fetchStatus !== "fetching") return false;
      const fullRefetch = !state.fetchMeta?.fetchMore;
      await queryClient.cancelQueries({ queryKey });
      return fullRefetch;
    }
    let refetch = await cancelFetch();
    setState(newState);
    let finalState = prevState;
    try {
      const res = img.media_type === "video"
        ? await publicApi.setVideoCustomerState(libraryUuid, img.uuid, newState)
        : await publicApi.setCustomerState(libraryUuid, img.uuid, newState);
      finalState = res.customer_state;
      setLikeError(null);
    } catch (err) {
      // Known API errors keep their own text. Anything else (a network TypeError,
      // Flask-Limiter's HTML 429 as "Request failed (429)") shows our own text.
      // Locked (password changed meanwhile): the refetch below brings up the form
      if (isGalleryLocked(err)) refetch = true;
      else setLikeError(isKnownApiError(err) ? { error: err } : { key: "public.likeFailed" });
    } finally {
      if (await cancelFetch()) refetch = true;
      setState(finalState);
      likesInFlight.current.delete(itemKey);
      if (refetch) queryClient.invalidateQueries({ queryKey });
    }
  }

  async function handleFinish() {
    setFinishError(null);
    setFinishing(true);
    try {
      await publicApi.finishLibrary(libraryUuid);
      queryClient.invalidateQueries({ queryKey: ["public-library", libraryUuid] });
    } catch (err) {
      if (isGalleryLocked(err)) {
        queryClient.invalidateQueries({ queryKey: ["public-library", libraryUuid] });
      } else {
        setFinishError(err instanceof Error ? { error: err } : { key: "public.finishFailed" });
      }
    } finally {
      setFinishing(false);
    }
  }

  async function handlePublicFiles(files: File[]) {
    const videoUploadsEnabled = library?.video_uploads_enabled ?? false;
    const newItems: UploadItem[] = files.map((f) => ({
      id: crypto.randomUUID(),
      file: f,
      status: "pending",
    }));
    setPublicQueue((q) => [...q, ...newItems]);
    const uploadedPhotos: string[] = [];

    for (const item of newItems) {
      setPublicQueue((q) =>
        q.map((i) => (i.id === item.id ? { ...i, status: "uploading", progress: 0 } : i))
      );
      try {
        if (isVideoFile(item.file) && videoUploadsEnabled) {
          const { uuid, upload_url } = await publicApi.initVideoUpload(
            libraryUuid, item.file.name, item.file.type, item.file.size
          );
          await xhrPutPublic(upload_url, item.file, item.file.type, (pct) => {
            setPublicQueue((q) =>
              q.map((i) => (i.id === item.id ? { ...i, progress: pct } : i))
            );
          });
          await publicApi.finalizeVideoUpload(libraryUuid, uuid);
          setPublicQueue((q) =>
            q.map((i) => (i.id === item.id ? { ...i, status: "processing", progress: 100 } : i))
          );
          for (let attempt = 0; attempt < 60; attempt++) {
            await new Promise((r) => setTimeout(r, 2000));
            const s = await publicApi.getVideoStatus(libraryUuid, uuid);
            if (s.processing_status === "ready" || s.processing_status === "failed") break;
          }
        } else {
          const { uuid } = await publicApi.uploadImage(libraryUuid, item.file);
          uploadedPhotos.push(uuid);
        }
        setPublicQueue((q) =>
          q.map((i) => (i.id === item.id ? { ...i, status: "done" } : i))
        );
      } catch (err) {
        const message: DisplayError = err instanceof Error ? { error: err } : { key: "watermark.uploadFailed" };
        if (isGalleryLocked(err)) {
          queryClient.invalidateQueries({ queryKey: ["public-library", libraryUuid] });
        }
        setPublicQueue((q) =>
          q.map((i) =>
            i.id === item.id ? { ...i, status: "error", error: message } : i
          )
        );
      }
    }
    // One refresh for the whole batch instead of one per file (no grid jump meanwhile),
    // then a poll until the worker has processed the new photos.
    setPendingUploads((current) => addPendingUploads(current, uploadedPhotos));
    queryClient.invalidateQueries({ queryKey: ["public-library", libraryUuid] });
  }

  function xhrPutPublic(
    url: string, file: File, contentType: string, onProgress?: (pct: number) => void
  ): Promise<void> {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("PUT", url);
      xhr.setRequestHeader("Content-Type", contentType);
      if (onProgress) {
        xhr.upload.addEventListener("progress", (e) => {
          if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
        });
      }
      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 300) resolve();
        else reject(new Error(`Upload failed (${xhr.status})`));
      });
      xhr.addEventListener("error", () => reject(new Error("Network error")));
      xhr.addEventListener("abort", () => reject(new Error("Upload aborted")));
      xhr.send(file);
    });
  }

  // Nothing of the gallery while locked, also not from pages still in the cache.
  // The component stays mounted, so the upload list is kept.
  if (locked) {
    return (
      <>
        <header className="app-bar app-bar--public">
          <div className="app-bar__row app-bar__row--top">
            <span className="app-bar__brand">Lumios</span>
            <div className="app-bar__lang">
              <LanguageSwitcher />
            </div>
          </div>
        </header>
        <GalleryPasswordForm libraryUuid={libraryUuid} onUnlocked={handleUnlocked} />
      </>
    );
  }

  return (
    <>
      <header className="app-bar app-bar--public">
        <div className="app-bar__row app-bar__row--top">
          <span className="app-bar__brand">Lumios</span>
          <div className="app-bar__lang">
            <LanguageSwitcher />
          </div>
        </div>
        <div className="app-bar__row app-bar__row--main">
          <div className="app-bar__title">
            {library?.name ?? t("library.fallbackName")}
          </div>
          {isFinished && (
            <span className="reviewed-chip" title={t("libraries.reviewed")}>
              <span className="material-icons" aria-hidden="true">check_circle</span>
              <span className="reviewed-chip__text">{t("libraries.reviewed")}</span>
            </span>
          )}
          {(likedCount > 0 || showLikedOnly) && (
            <button
              className={`btn ${showLikedOnly ? "btn-tonal" : "btn-outlined"}`}
              onClick={() => setShowLikedOnly((v) => !v)}
            >
              <span className="material-icons" style={{ fontSize: 18, color: showLikedOnly ? "var(--clr-error)" : undefined }}>favorite</span>
              {likedCount}
            </button>
          )}
          {!isFinished && likedCount > 0 && (
            <button
              className="btn btn-contained"
              onClick={handleFinish}
              disabled={finishing}
              title={t("public.doneTitle")}
              aria-label={finishing ? t("common.sending") : t("public.done")}
            >
              <span className="material-icons">done_all</span>
              {finishing ? (
                t("common.sending")
              ) : (
                <>
                  <span className="app-bar__label-long">{t("public.done")}</span>
                  <span className="app-bar__label-short">
                    {t("public.doneShort", { count: likedCount })}
                  </span>
                </>
              )}
            </button>
          )}
          {library?.download_enabled && allImages.length > 0 && (
            <a
              className="btn btn-outlined"
              href={zipUrl}
              onClick={(e) => {
                if (platform === "other") return;
                e.preventDefault();
                setShowZipHelp(true);
              }}
              title={t("public.downloadAllTitle")}
              aria-label={t("public.downloadAllTitle")}
            >
              <span className="material-icons">download</span>
              <span className="app-bar__label-long">{t("public.downloadAll")}</span>
            </a>
          )}
        </div>
      </header>
      {inApp && library?.download_enabled && <InAppBrowserHint platform={platform} />}
      {finishError && (
        <div className="alert alert--error" style={{ margin: "0.5rem 1.5rem" }}>
          {displayErrorMessage(finishError, t)}
        </div>
      )}
      {likeError && (
        <div className="alert alert--error" style={{ margin: "0.5rem 1.5rem" }}>
          {displayErrorMessage(likeError, t)}
        </div>
      )}

      <main className="page-content">
        {library?.public_upload_enabled && !isFinished && (
          <>
            <DropZone onFiles={handlePublicFiles} compact={allImages.length > 0} />
            <UploadQueue items={publicQueue} />
          </>
        )}

        {isLoading && (
          <div className="photo-grid">
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <div key={i} className="skeleton photo-tile photo-tile--skeleton" />
            ))}
          </div>
        )}

        {isError && (
          <div className="empty-state">
            <span style={{ fontSize: 72, opacity: 0.50 }}>😔</span>
            <p style={{ fontSize: "1.5rem", fontWeight: 600 }}>{t("public.notFound")}</p>
          </div>
        )}

        {!isLoading && !isError && allImages.length === 0 && !library?.public_upload_enabled && (
          <div className="empty-state">
            <span className="material-icons">photo_library</span>
            <p>{t("public.empty")}</p>
          </div>
        )}

        {!isLoading && !isError && allImages.length === 0 && library?.public_upload_enabled && !isFinished && null}

        {!isLoading && !isError && allImages.length > 0 && (
          visibleImages.length > 0 ? (
            <div className="photo-grid">
              {visibleImages.map((img, idx) => {
                const isVideo = img.media_type === "video";
                // Customers only receive photos with a ready preview; the check
                // still keeps an <img> without a source off the grid.
                const isProcessing = isVideo
                  ? img.processing_status !== "ready"
                  : img.processing_status !== undefined && img.processing_status !== "ready";
                return (
                <div key={img.uuid} className="photo-tile">
                  {isVideo && !isProcessing && (
                    <div className="photo-tile__play-badge">
                      <span className="material-icons">play_circle</span>
                    </div>
                  )}
                  {isVideo && img.hevc_warning && (
                    <div className="photo-tile__hevc-badge" title={t("library.hevcShort")}>
                      <span className="material-icons">warning</span>
                    </div>
                  )}
                  {isProcessing ? (
                    <div className="photo-tile__img photo-tile__img--processing" style={{ display: "flex", alignItems: "center", justifyContent: "center", background: "var(--clr-surface-var)" }}>
                      <span className="material-icons" style={{ fontSize: 36, color: "var(--clr-on-surface-var)", animation: img.processing_status === "failed" ? undefined : "spin 1.5s linear infinite" }}>
                        {img.processing_status === "failed" ? "error_outline" : "hourglass_top"}
                      </span>
                    </div>
                  ) : (
                    <img
                      src={img.thumb_url ?? undefined}
                      alt={img.filename}
                      className="photo-tile__img"
                      loading="lazy"
                      onClick={() => setViewImageIndex(idx)}
                      style={{ cursor: "pointer" }}
                    />
                  )}
                  {!isProcessing && (
                    <button
                      className={`photo-tile__like ${img.customer_state === "liked" ? "photo-tile__like--active" : ""}`}
                      onClick={() => toggleLike(img)}
                      title={img.customer_state === "liked" ? t("library.removeLike") : isVideo ? t("public.likeVideo") : t("public.likePhoto")}
                    >
                      <span className="material-icons">
                        {img.customer_state === "liked" ? "favorite" : "favorite_border"}
                      </span>
                    </button>
                  )}
                  {img.download_url && (
                    <a
                      className="photo-tile__download"
                      href={img.download_url}
                      onClick={(e) => {
                        if (platform === "other" || isVideo) return;
                        e.preventDefault();
                        setSavePhoto({ ...img, download_url: img.download_url! });
                      }}
                      title={isVideo ? t("public.downloadVideo") : t("public.downloadPhoto")}
                    >
                      <span className="material-icons">download</span>
                    </a>
                  )}
                </div>
              );})}
            </div>
          ) : (
            <div className="empty-state">
              <span className="material-icons">favorite_border</span>
              <p>{t("library.noLiked")}</p>
            </div>
          )
        )}

        {!showLikedOnly && (
          <InfiniteScrollSentinel
            hasNextPage={hasNextPage}
            isFetchingNextPage={isFetchingNextPage}
            fetchNextPage={fetchNextPage}
          />
        )}

        {viewImageIndex !== null && viewImageIndex < visibleImages.length && (
          <PublicLightbox
            images={visibleImages}
            currentIndex={viewImageIndex}
            onClose={() => setViewImageIndex(null)}
            onNavigate={setViewImageIndex}
            onToggleLike={toggleLike}
            likeError={likeError ? displayErrorMessage(likeError, t) : null}
            hasNextPage={hasNextPage}
            isFetchingNextPage={isFetchingNextPage}
            fetchNextPage={fetchNextPage}
          />
        )}
      </main>

      {savePhoto && (
        <PhotoDownloadDialog image={savePhoto} platform={platform} onClose={closeSavePhoto} />
      )}
      {showZipHelp && (
        <ZipDownloadDialog href={zipUrl} platform={platform} inApp={inApp} onClose={closeZipHelp} />
      )}
    </>
  );
}
