// Download help for phones: one photo via the share sheet, or what happens to the ZIP.

import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { PublicImage } from "../api/public";
import type { Platform } from "../public/browserEnv.ts";
import { canShareFile, fetchPhotoFile, sharePhotoFile } from "../public/sharePhoto.ts";

function Dialog({ title, onClose, children }: { title: string; onClose: () => void; children: ReactNode }) {
  const titleId = useId();
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    ref.current?.focus();
  }, []);

  useEffect(() => {
    function handleKey(e: KeyboardEvent) {
      if (e.key === "Escape") onClose();
    }
    window.addEventListener("keydown", handleKey);
    return () => window.removeEventListener("keydown", handleKey);
  }, [onClose]);

  return (
    <div className="dialog-overlay dialog-overlay--download" onClick={onClose}>
      <div
        ref={ref}
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id={titleId}>{title}</h2>
        {children}
      </div>
    </div>
  );
}

type FileState = { status: "loading" } | { status: "ready"; file: File } | { status: "unavailable" };

export function PhotoDownloadDialog({
  image,
  platform,
  onClose,
}: {
  image: PublicImage & { download_url: string };
  platform: Platform;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<FileState>({ status: "loading" });

  // Fetched before the tap: share() needs a fresh user gesture, which a slow
  // request between tap and share() would use up.
  useEffect(() => {
    if (typeof navigator.share !== "function") {
      setState({ status: "unavailable" });
      return;
    }
    const controller = new AbortController();
    fetchPhotoFile(fetch, image.download_url, image.filename, controller.signal)
      .then((file) => {
        if (controller.signal.aborted) return;
        setState(canShareFile(navigator, file) ? { status: "ready", file } : { status: "unavailable" });
      })
      .catch(() => {
        if (!controller.signal.aborted) setState({ status: "unavailable" });
      });
    return () => controller.abort();
  }, [image.download_url, image.filename]);

  // A second share() while the sheet is opening rejects, which is not a failure.
  const sharing = useRef(false);

  async function share() {
    if (state.status !== "ready" || sharing.current) return;
    sharing.current = true;
    const result = await sharePhotoFile(navigator, state.file);
    sharing.current = false;
    if (result === "shared") onClose();
    else if (result === "failed") setState({ status: "unavailable" });
  }

  return (
    <Dialog title={t("public.savePhoto.title")} onClose={onClose}>
      {state.status === "unavailable" ? (
        <p>{t("public.savePhoto.unavailable")}</p>
      ) : (
        <p>{platform === "ios" ? t("public.savePhoto.iosNext") : t("public.savePhoto.androidNext")}</p>
      )}
      <div className="dialog__actions">
        <button className="btn btn-text" onClick={onClose}>
          {t("common.close")}
        </button>
        <a
          className={`btn ${state.status === "unavailable" ? "btn-contained" : "btn-outlined"}`}
          href={image.download_url}
        >
          <span className="material-icons" style={{ fontSize: 18 }}>download</span>
          {t("public.savePhoto.asFile")}
        </a>
        {state.status !== "unavailable" && (
          <button className="btn btn-contained" onClick={share} disabled={state.status !== "ready"}>
            <span className="material-icons" style={{ fontSize: 18 }}>
              {platform === "ios" ? "ios_share" : "share"}
            </span>
            {state.status === "loading"
              ? t("public.savePhoto.preparing")
              : platform === "ios"
                ? t("public.savePhoto.shareIos")
                : t("public.savePhoto.shareAndroid")}
          </button>
        )}
      </div>
    </Dialog>
  );
}

export function ZipDownloadDialog({
  href,
  platform,
  inApp,
  onClose,
}: {
  href: string;
  platform: Platform;
  inApp: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Dialog title={t("public.zipHelp.title")} onClose={onClose}>
      {inApp && (
        <p>
          <strong>
            {platform === "ios" ? t("public.zipHelp.inAppIos") : t("public.zipHelp.inAppAndroid")}
          </strong>
        </p>
      )}
      <p>{platform === "ios" ? t("public.zipHelp.ios") : t("public.zipHelp.android")}</p>
      <div className="dialog__actions">
        <button className="btn btn-text" onClick={onClose}>
          {t("common.close")}
        </button>
        <a className="btn btn-contained" href={href}>
          <span className="material-icons" style={{ fontSize: 18 }}>download</span>
          {t("public.zipHelp.start")}
        </a>
      </div>
    </Dialog>
  );
}
