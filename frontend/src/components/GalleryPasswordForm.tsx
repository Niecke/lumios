// Shown to a customer in place of a password-protected gallery.

import { useState } from "react";
import { useTranslation } from "react-i18next";
import { displayErrorMessage, isKnownApiError, type DisplayError } from "../api/errors";
import { publicApi } from "../api/public";

export function GalleryPasswordForm({
  libraryUuid,
  onUnlocked,
}: {
  libraryUuid: string;
  onUnlocked: () => void;
}) {
  const { t } = useTranslation();
  const [password, setPassword] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<DisplayError | null>(null);

  async function handleSubmit(e: { preventDefault(): void }) {
    e.preventDefault();
    setError(null);
    setPending(true);
    try {
      await publicApi.unlock(libraryUuid, password);
      onUnlocked();
    } catch (err) {
      // The rate limiter answers 429 with an HTML page, which has no own text
      if ((err as { status?: number }).status === 429) setError({ key: "errors.tooManyAttempts" });
      else setError(isKnownApiError(err) ? { error: err } : { key: "public.unlockFailed" });
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-page">
      <div className="login-box">
        <h2 className="gallery-lock__title">{t("public.lockedTitle")}</h2>
        <p className="login-pending">{t("public.lockedText")}</p>
        {error && (
          <div className="flash" role="alert">
            {displayErrorMessage(error, t)}
          </div>
        )}
        <form className="login-form" onSubmit={handleSubmit}>
          <div className="text-field">
            <label htmlFor="gallery-password">{t("common.password")}</label>
            <input
              id="gallery-password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              autoFocus
            />
          </div>
          <button type="submit" className="btn btn-contained gallery-lock__submit" disabled={pending}>
            {pending ? t("common.sending") : t("public.unlock")}
          </button>
        </form>
      </div>
    </main>
  );
}
