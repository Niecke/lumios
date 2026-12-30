// Which phone platform is the customer on, and is the gallery open inside an app's
// own browser? Best effort from the user agent. Framework-free so the node test
// runner can import it.

export type Platform = "ios" | "android" | "other";

export interface UserAgentInfo {
  userAgent: string;
  maxTouchPoints: number;
}

export interface BrowserEnv {
  platform: Platform;
  inApp: boolean;
}

export function detectPlatform({ userAgent, maxTouchPoints }: UserAgentInfo): Platform {
  if (/iPhone|iPad|iPod/.test(userAgent)) return "ios";
  // iPadOS asks for desktop sites and calls itself a Mac; Macs have no touch screen.
  if (userAgent.includes("Macintosh") && maxTouchPoints > 1) return "ios";
  if (userAgent.includes("Android")) return "android";
  return "other";
}

// Checked first: several apps look like a normal browser to the generic checks below.
const APP_TOKENS =
  /Instagram|FBAN|FBAV|FB_IAB|musical_ly|trill_|BytedanceWebview|WhatsApp\/|LinkedInApp|Pinterest\/|Snapchat/;

export function isInAppBrowser({
  userAgent,
  maxTouchPoints,
  standalone,
}: UserAgentInfo & { standalone: boolean }): boolean {
  const platform = detectPlatform({ userAgent, maxTouchPoints });
  // A home screen app has no Safari/ token either, but is not another app's browser.
  if (platform === "other" || standalone) return false;
  if (APP_TOKENS.test(userAgent)) return true;
  if (platform === "android") return userAgent.includes("; wv)");
  return userAgent.includes("AppleWebKit") && !userAgent.includes("Safari/");
}

export function currentBrowserEnv(): BrowserEnv {
  const { userAgent, maxTouchPoints } = navigator;
  const standalone =
    (navigator as { standalone?: boolean }).standalone === true ||
    window.matchMedia("(display-mode: standalone)").matches;
  return {
    platform: detectPlatform({ userAgent, maxTouchPoints }),
    inApp: isInAppBrowser({ userAgent, maxTouchPoints, standalone }),
  };
}
