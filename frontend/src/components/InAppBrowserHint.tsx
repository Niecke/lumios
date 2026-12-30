import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { Platform } from "../public/browserEnv.ts";
import { copyText } from "../public/copyLink.ts";

// Shown when the gallery is open inside another app's browser, where downloads
// often fail. The link stays exactly as the customer received it.
export function InAppBrowserHint({ platform }: { platform: Platform }) {
  const { t } = useTranslation();
  const [dismissed, setDismissed] = useState(false);
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const url = window.location.href;

  if (dismissed) return null;

  async function copy() {
    if (await copyText(url)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } else {
      setCopyFailed(true);
    }
  }

  return (
    <div className="inapp-hint" role="region" aria-label={t("public.inApp.title")}>
      <p className="inapp-hint__text">
        {platform === "ios" ? t("public.inApp.ios") : t("public.inApp.android")}
      </p>
      <button className="icon-btn inapp-hint__close" onClick={() => setDismissed(true)} title={t("common.close")}>
        <span className="material-icons">close</span>
      </button>
      <button className="btn btn-contained" onClick={copy}>
        <span className="material-icons" style={{ fontSize: 18 }}>
          {copied ? "check" : "content_copy"}
        </span>
        {copied ? t("library.copied") : t("public.inApp.copy")}
      </button>
      {copyFailed && (
        // autoFocus + select on focus: the link is ready to be copied by hand
        <input
          type="text"
          readOnly
          autoFocus
          value={url}
          aria-label={t("public.inApp.link")}
          className="share-dialog__url"
          onFocus={(e) => e.target.select()}
        />
      )}
    </div>
  );
}
