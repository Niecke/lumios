import { test } from "node:test";
import assert from "node:assert/strict";
import { detectPlatform, isInAppBrowser, type Platform } from "../src/public/browserEnv.ts";

const IOS = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)";
const ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko)";
const ANDROID_WV = "Mozilla/5.0 (Linux; Android 14; Pixel 8; wv) AppleWebKit/537.36 (KHTML, like Gecko)";
const MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)";
const CHROME = "Chrome/130.0.0.0 Mobile Safari/537.36";

// [name, userAgent, platform, inApp, maxTouchPoints]
const cases: [string, string, Platform, boolean, number?][] = [
  ["Instagram iOS", `${IOS} Mobile/15E148 Instagram 350.0.0 (iPhone15,2) Safari/604.1`, "ios", true],
  ["Instagram Android", `${ANDROID_WV} Version/4.0 ${CHROME} Instagram 350.0.0 Android`, "android", true],
  ["Facebook iOS", `${IOS} Mobile/15E148 [FBAN/FBIOS;FBAV/480.0.0]`, "ios", true],
  ["Facebook Android without wv", `${ANDROID} ${CHROME} [FB_IAB/FB4A;FBAV/480.0.0;]`, "android", true],
  ["TikTok iOS", `${IOS} Mobile/15E148 musical_ly_36.0.0 BytedanceWebview/d8a21c6 Safari/604.1`, "ios", true],
  ["generic Android WebView", `${ANDROID_WV} Version/4.0 ${CHROME}`, "android", true],
  ["generic iOS WebView", `${IOS} Mobile/15E148`, "ios", true],
  ["iPhone Safari", `${IOS} Version/18.5 Mobile/15E148 Safari/604.1`, "ios", false],
  ["Chrome iOS", `${IOS} CriOS/130.0.6723.90 Mobile/15E148 Safari/604.1`, "ios", false],
  ["Firefox iOS", `${IOS} FxiOS/132.0 Mobile/15E148 Safari/605.1.15`, "ios", false],
  ["Edge iOS", `${IOS} Version/18.0 EdgiOS/130.0 Mobile/15E148 Safari/604.1`, "ios", false],
  ["Chrome Android", `${ANDROID} ${CHROME}`, "android", false],
  ["Samsung Internet", `${ANDROID} SamsungBrowser/26.0 ${CHROME}`, "android", false],
  ["desktop Chrome", `${MAC} Chrome/130.0.0.0 Safari/537.36`, "other", false],
  ["desktop Safari", `${MAC} Version/18.0 Safari/605.1.15`, "other", false],
  ["iPadOS desktop mode", `${MAC} Version/18.0 Safari/605.1.15`, "ios", false, 5],
];

for (const [name, userAgent, platform, inApp, touch] of cases) {
  test(`${name}: ${platform}, in-app ${inApp}`, () => {
    const info = { userAgent, maxTouchPoints: touch ?? (platform === "other" ? 0 : 5) };
    assert.equal(detectPlatform(info), platform);
    assert.equal(isInAppBrowser({ ...info, standalone: false }), inApp);
  });
}

test("an iOS home screen app is not an in-app browser", () => {
  const info = { userAgent: `${IOS} Mobile/15E148`, maxTouchPoints: 5 };
  assert.equal(isInAppBrowser({ ...info, standalone: true }), false);
});
