/**
 * Share-link (customer) flow integration tests.
 *
 * These tests cover the critical unauthenticated customer path:
 *   1. Open a public library by UUID
 *   2. Toggle the "liked" state of an image
 *   3. Finish / mark selection complete
 *
 * Test data is set up in beforeAll via the authenticated photographer API and
 * torn down in afterAll. No external mocks — real backend + real DB + real Versity Gateway.
 */
import { test, expect, type APIRequestContext, type Browser, type Page } from "@playwright/test";
import {
  API,
  PHOTOGRAPHER_EMAIL,
  PHOTOGRAPHER_PASSWORD,
  login,
  bearer,
  TINY_JPEG,
  waitForPhotoReady,
} from "./helpers";

// Shared state populated in beforeAll
let token: string;
let libraryId: number;
let libraryUuid: string;
let imageUuid: string;

test.beforeAll(async ({ request }) => {
  token = await login(request, PHOTOGRAPHER_EMAIL, PHOTOGRAPHER_PASSWORD);

  // Create a library for this test run
  const libResp = await request.post(`${API}/libraries`, {
    headers: bearer(token),
    data: { name: "Share-link test library" },
  });
  expect(libResp.status()).toBe(201);
  const lib = await libResp.json();
  libraryId = lib.id;
  libraryUuid = lib.uuid;

  // Upload a tiny JPEG so we can test the like + finish flow
  const uploadResp = await request.post(
    `${API}/libraries/${libraryId}/images`,
    {
      headers: bearer(token),
      multipart: {
        file: {
          name: "test.jpg",
          mimeType: "image/jpeg",
          buffer: TINY_JPEG,
        },
      },
    },
  );
  expect(uploadResp.status()).toBe(201);
  const img = await uploadResp.json();
  imageUuid = img.uuid;
  // Customers only see photos the worker has processed.
  await waitForPhotoReady(request, token, libraryId, img.id);
});

test.afterAll(async ({ request }) => {
  if (libraryId) {
    await request.delete(`${API}/libraries/${libraryId}`, {
      headers: bearer(token),
    });
  }
});

// ---------------------------------------------------------------------------
// Public library access
// ---------------------------------------------------------------------------

test("GET public library returns library metadata and images", async ({
  request,
}) => {
  const resp = await request.get(
    `${API}/public/libraries/${libraryUuid}`,
  );
  expect(resp.status()).toBe(200);
  const body = await resp.json();

  expect(body.library.uuid).toBe(libraryUuid);
  expect(body.library.name).toBe("Share-link test library");
  expect(Array.isArray(body.images)).toBe(true);
  expect(body.total).toBe(1);

  const img = body.images[0];
  expect(img.uuid).toBe(imageUuid);
  expect(img.customer_state).toBe("none");
  // Preview / thumb URLs must be present (no originals served to customers)
  expect(typeof img.preview_url).toBe("string");
  expect(typeof img.thumb_url).toBe("string");
  expect(img.preview_url).not.toContain("originals");
});

test("GET public library returns 404 for unknown UUID", async ({ request }) => {
  const resp = await request.get(
    `${API}/public/libraries/00000000-0000-0000-0000-000000000000`,
  );
  expect(resp.status()).toBe(404);
});

test("GET private library returns 404", async ({ request }) => {
  // Make the library private via the photographer API
  const patch = await request.patch(`${API}/libraries/${libraryId}`, {
    headers: bearer(token),
    data: { is_private: true },
  });
  expect(patch.status()).toBe(200);

  // Public endpoint should now return 404
  const pub = await request.get(
    `${API}/public/libraries/${libraryUuid}`,
  );
  expect(pub.status()).toBe(404);

  // Restore to public for remaining tests
  const restore = await request.patch(`${API}/libraries/${libraryId}`, {
    headers: bearer(token),
    data: { is_private: false },
  });
  expect(restore.status()).toBe(200);
});

// ---------------------------------------------------------------------------
// Image state (customer "likes")
// ---------------------------------------------------------------------------

test("PATCH image state to liked updates customer_state", async ({
  request,
}) => {
  const resp = await request.patch(
    `${API}/public/libraries/${libraryUuid}/images/${imageUuid}/state`,
    { data: { customer_state: "liked" } },
  );
  expect(resp.status()).toBe(200);
  const body = await resp.json();
  expect(body.uuid).toBe(imageUuid);
  expect(body.customer_state).toBe("liked");
});

test("PATCH image state to none removes the like", async ({ request }) => {
  const resp = await request.patch(
    `${API}/public/libraries/${libraryUuid}/images/${imageUuid}/state`,
    { data: { customer_state: "none" } },
  );
  expect(resp.status()).toBe(200);
  expect((await resp.json()).customer_state).toBe("none");
});

test("PATCH image state with invalid value returns 400", async ({ request }) => {
  const resp = await request.patch(
    `${API}/public/libraries/${libraryUuid}/images/${imageUuid}/state`,
    { data: { customer_state: "invalid_value" } },
  );
  expect(resp.status()).toBe(400);
});

// ---------------------------------------------------------------------------
// Finish (mark selection complete)
// ---------------------------------------------------------------------------

test("POST finish without any liked images returns 422", async ({ request }) => {
  // Ensure image is in 'none' state first
  await request.patch(
    `${API}/public/libraries/${libraryUuid}/images/${imageUuid}/state`,
    { data: { customer_state: "none" } },
  );

  const resp = await request.post(
    `${API}/public/libraries/${libraryUuid}/finish`,
  );
  expect(resp.status()).toBe(422);
});

test("POST finish with at least one liked image succeeds", async ({
  request,
}) => {
  // Like the image first
  await request.patch(
    `${API}/public/libraries/${libraryUuid}/images/${imageUuid}/state`,
    { data: { customer_state: "liked" } },
  );

  const resp = await request.post(
    `${API}/public/libraries/${libraryUuid}/finish`,
  );
  expect(resp.status()).toBe(200);
  const body = await resp.json();
  expect(body.uuid).toBe(libraryUuid);
  expect(typeof body.finished_at).toBe("string");
});

test("POST finish on an already-finished library returns 409", async ({
  request,
}) => {
  // Library is already finished from the previous test
  const resp = await request.post(
    `${API}/public/libraries/${libraryUuid}/finish`,
  );
  expect(resp.status()).toBe(409);
});

// ---------------------------------------------------------------------------
// Customer gallery header in the browser (#737)
//
// Needs the frontend container: FRONTEND_URL points at it (e2e-tests.yml sets
// it). Without it these tests are skipped, so an API-only run still works.
// The SPA opens in German on a first visit.
// ---------------------------------------------------------------------------

const FRONTEND_URL = process.env.FRONTEND_URL;

test.describe("customer gallery header", () => {
  test.skip(!FRONTEND_URL, "FRONTEND_URL not set (frontend container not running)");

  // A long name, so the title has to shrink (ellipsis) on a phone.
  const LONG_NAME =
    "Hochzeit Anna und Benedikt im Schlosspark Schönbrunn, Sommer 2026";
  let headerLibraryId: number;
  let headerLibraryUuid: string;
  let headerImageUuid: string;

  async function createLibrary(request: APIRequestContext, imageCount = 1) {
    const libResp = await request.post(`${API}/libraries`, {
      headers: bearer(token),
      data: { name: LONG_NAME },
    });
    expect(libResp.status()).toBe(201);
    const lib = await libResp.json();
    const patch = await request.patch(`${API}/libraries/${lib.id}`, {
      headers: bearer(token),
      data: { download_enabled: true },
    });
    expect(patch.status()).toBe(200);
    const imageIds: number[] = [];
    const imageUuids: string[] = [];
    for (let i = 0; i < imageCount; i++) {
      const upload = await request.post(`${API}/libraries/${lib.id}/images`, {
        headers: bearer(token),
        multipart: {
          file: { name: `test-${i}.jpg`, mimeType: "image/jpeg", buffer: TINY_JPEG },
        },
      });
      expect(upload.status()).toBe(201);
      const img = await upload.json();
      imageIds.push(img.id as number);
      imageUuids.push(img.uuid as string);
    }
    // Customers only see photos the worker has processed.
    for (const imageId of imageIds) {
      await waitForPhotoReady(request, token, lib.id, imageId);
    }
    return { id: lib.id as number, uuid: lib.uuid as string, imageUuid: imageUuids[0], imageUuids };
  }

  async function likeAll(request: APIRequestContext, uuid: string, imageUuids: string[]) {
    for (const imageUuid of imageUuids) {
      const like = await request.patch(
        `${API}/public/libraries/${uuid}/images/${imageUuid}/state`,
        { data: { customer_state: "liked" } },
      );
      expect(like.status()).toBe(200);
    }
  }

  test.beforeAll(async ({ request }) => {
    const lib = await createLibrary(request);
    headerLibraryId = lib.id;
    headerLibraryUuid = lib.uuid;
    headerImageUuid = lib.imageUuid;
    // One liked photo: the heart counter and the finish button are shown.
    const like = await request.patch(
      `${API}/public/libraries/${headerLibraryUuid}/images/${headerImageUuid}/state`,
      { data: { customer_state: "liked" } },
    );
    expect(like.status()).toBe(200);
  });

  test.afterAll(async ({ request }) => {
    if (headerLibraryId) {
      await request.delete(`${API}/libraries/${headerLibraryId}`, {
        headers: bearer(token),
      });
    }
  });

  async function openGallery(page: Page, uuid: string, width: number) {
    await page.setViewportSize({ width, height: 800 });
    await page.goto(`${FRONTEND_URL}/library/${uuid}`);
    await expect(page.locator("header .app-bar__title")).toHaveText(LONG_NAME);
    // Measure only after the web fonts are in: until Material Icons loads, a
    // ligature like "done_all" is drawn as plain text and the header is a few
    // pixels wider (603px at 600px with two-digit counts).
    await page.evaluate(() => document.fonts.ready);
  }

  async function expectNoSidewaysScroll(page: Page) {
    const { scrollWidth, innerWidth } = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(scrollWidth).toBeLessThanOrEqual(innerWidth);
  }

  for (const width of [320, 390, 430]) {
    test(`fits ${width}px without sideways scroll or login link`, async ({ page }) => {
      await openGallery(page, headerLibraryUuid, width);
      const header = page.locator("header.app-bar");
      await expect(header.locator(".app-bar__brand")).toBeVisible();
      await expect(header.locator(".lang-switch")).toBeVisible();
      await expect(header.locator(".app-bar__title")).toBeVisible();
      await expect(header.locator('a[href="/login"]')).toHaveCount(0);
      await expectNoSidewaysScroll(page);
    });
  }

  test("shows the short finish label with the count at 390px", async ({ page }) => {
    await openGallery(page, headerLibraryUuid, 390);
    const finish = page.locator('header button[title="Ihre Auswahl als abgeschlossen markieren"]');
    await expect(finish).toHaveText(/^\s*done_all\s*Abschließen \(1\)\s*$/, { useInnerText: true });
    // Download-all is icon-only on a phone.
    const download = page.locator("header a.btn[href$='/download']");
    await expect(download).toHaveText(/^\s*download\s*$/, { useInnerText: true });
  });

  test("keeps the one-row header with long labels at 1280px", async ({ page }) => {
    await openGallery(page, headerLibraryUuid, 1280);
    const header = page.locator("header.app-bar");
    const finish = header.locator('button[title="Ihre Auswahl als abgeschlossen markieren"]');
    await expect(finish).toHaveText(/^\s*done_all\s*Auswahl abschließen\s*$/, { useInnerText: true });
    await expect(header.locator("a.btn[href$='/download']")).toContainText("Alle herunterladen", { useInnerText: true });
    await expect(header.locator('a[href="/login"]')).toHaveCount(0);
    const box = await header.boundingBox();
    expect(box?.height).toBe(64);
  });

  test("fits 320px for a finished gallery with the reviewed chip", async ({ page, request }) => {
    const lib = await createLibrary(request);
    try {
      await likeAll(request, lib.uuid, lib.imageUuids);
      const finish = await request.post(`${API}/public/libraries/${lib.uuid}/finish`);
      expect(finish.status()).toBe(200);
      await openGallery(page, lib.uuid, 320);
      await expect(page.locator("header .reviewed-chip")).toBeVisible();
      await expectNoSidewaysScroll(page);
    } finally {
      await request.delete(`${API}/libraries/${lib.id}`, { headers: bearer(token) });
    }
  });

  test("fits 320px with two-digit like counts and keeps the title readable", async ({ page, request }) => {
    const lib = await createLibrary(request, 12);
    try {
      await likeAll(request, lib.uuid, lib.imageUuids);
      await openGallery(page, lib.uuid, 320);
      const header = page.locator("header.app-bar");
      await expect(
        header.locator('button[title="Ihre Auswahl als abgeschlossen markieren"]'),
      ).toHaveText(/Abschließen \(12\)/, { useInnerText: true });
      await expect(header.locator("a.btn[href$='/download']")).toBeVisible();
      await expectNoSidewaysScroll(page);
      const title = await header.locator(".app-bar__title").boundingBox();
      expect(title?.width).toBeGreaterThan(60);
    } finally {
      await request.delete(`${API}/libraries/${lib.id}`, { headers: bearer(token) });
    }
  });

  test("fits 667px (landscape phone) in one row with short labels", async ({ page }) => {
    await openGallery(page, headerLibraryUuid, 667);
    const header = page.locator("header.app-bar");
    const finish = header.locator('button[title="Ihre Auswahl als abgeschlossen markieren"]');
    await expect(finish).toHaveText(/^\s*done_all\s*Abschließen \(1\)\s*$/, { useInnerText: true });
    const box = await header.boundingBox();
    expect(box?.height).toBe(64);
    await expectNoSidewaysScroll(page);
  });

  // The title must never be drawn over the buttons in the one-row header.
  async function expectTitleClearOfButtons(page: Page) {
    const header = page.locator("header.app-bar");
    const title = await header.locator(".app-bar__title").boundingBox();
    const finish = await header
      .locator('button[title="Ihre Auswahl als abgeschlossen markieren"]')
      .boundingBox();
    const heart = await header.locator("button.btn").first().boundingBox();
    expect(title && finish && heart).toBeTruthy();
    const buttonsLeft = Math.min(finish!.x, heart!.x);
    expect(title!.x + title!.width).toBeLessThanOrEqual(buttonsLeft);
    expect(title!.width).toBeGreaterThan(60);
  }

  for (const [width, label] of [
    [760, "Abschließen (1)"],
    [1024, "Auswahl abschließen"],
  ] as const) {
    test(`keeps the title clear of the buttons at ${width}px`, async ({ page }) => {
      await openGallery(page, headerLibraryUuid, width);
      const header = page.locator("header.app-bar");
      await expect(
        header.locator('button[title="Ihre Auswahl als abgeschlossen markieren"]'),
      ).toContainText(label, { useInnerText: true });
      const box = await header.boundingBox();
      expect(box?.height).toBe(64);
      await expectNoSidewaysScroll(page);
      await expectTitleClearOfButtons(page);
    });
  }

  test("keeps the title readable at 600px with two-digit like counts", async ({ page, request }) => {
    const lib = await createLibrary(request, 12);
    try {
      await likeAll(request, lib.uuid, lib.imageUuids);
      await openGallery(page, lib.uuid, 600);
      await expectNoSidewaysScroll(page);
      await expectTitleClearOfButtons(page);
    } finally {
      await request.delete(`${API}/libraries/${lib.id}`, { headers: bearer(token) });
    }
  });
});

// ---------------------------------------------------------------------------
// Download help on phones and in in-app browsers (#859)
//
// Each test opens its own context with a phone user agent. Needs the frontend
// container, like the header tests above.
// ---------------------------------------------------------------------------

test.describe("customer gallery downloads", () => {
  test.skip(!FRONTEND_URL, "FRONTEND_URL not set (frontend container not running)");

  const IPHONE =
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)";
  const UA = {
    instagram: `${IPHONE} Mobile/15E148 Instagram 350.0.0 (iPhone15,2) Safari/604.1`,
    safari: `${IPHONE} Version/18.5 Mobile/15E148 Safari/604.1`,
    android:
      "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36",
    desktop:
      "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
  };

  let id: number;
  let uuid: string;

  test.beforeAll(async ({ request }) => {
    const lib = await request.post(`${API}/libraries`, {
      headers: bearer(token),
      data: { name: "Download help" },
    });
    expect(lib.status()).toBe(201);
    ({ id, uuid } = await lib.json());
    const patch = await request.patch(`${API}/libraries/${id}`, {
      headers: bearer(token),
      data: { download_enabled: true },
    });
    expect(patch.status()).toBe(200);
    const upload = await request.post(`${API}/libraries/${id}/images`, {
      headers: bearer(token),
      multipart: { file: { name: "test.jpg", mimeType: "image/jpeg", buffer: TINY_JPEG } },
    });
    expect(upload.status()).toBe(201);
    await waitForPhotoReady(request, token, id, (await upload.json()).id);
  });

  test.afterAll(async ({ request }) => {
    if (id) await request.delete(`${API}/libraries/${id}`, { headers: bearer(token) });
  });

  async function open(
    browser: Browser,
    userAgent: string,
    { width = 390, suffix = "", phone = true } = {},
  ) {
    const context = await browser.newContext({
      userAgent,
      viewport: { width, height: 800 },
      hasTouch: phone,
    });
    // Records what is handed to the share sheet; headless Chromium has none.
    await context.addInitScript(() => {
      const shared: string[][] = [];
      Object.assign(window, { shared });
      Object.defineProperty(navigator, "canShare", { value: () => true, configurable: true });
      Object.defineProperty(navigator, "share", {
        value: async (data: { files: File[] }) => {
          shared.push(data.files.map((f) => `${f.name} ${f.type}`));
        },
        configurable: true,
      });
    });
    const page = await context.newPage();
    await page.goto(`${FRONTEND_URL}/library/${uuid}${suffix}`);
    await expect(page.locator(".photo-tile__download")).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    return { context, page };
  }

  const scrollsSideways = (page: Page) =>
    page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);

  test("in-app browser: hint with a copy button for the unchanged link", async ({ browser }) => {
    const { context, page } = await open(browser, UA.instagram, { suffix: "?x=1#y" });
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const hint = page.locator(".inapp-hint");
    await expect(hint).toContainText("Safari");
    await hint.getByRole("button", { name: /Link kopieren/ }).click();
    await expect(hint.getByRole("button", { name: /Kopiert/ })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(page.url());
    expect(page.url()).toContain("?x=1#y");
    for (const width of [320, 390]) {
      await page.setViewportSize({ width, height: 800 });
      expect(await scrollsSideways(page)).toBe(false);
    }
    await hint.getByTitle("Schließen").click();
    await expect(hint).toHaveCount(0);
    await context.close();
  });

  test("iPhone Safari: no hint, the photo is handed to the share sheet", async ({ browser }) => {
    const { context, page } = await open(browser, UA.safari);
    await expect(page.locator(".inapp-hint")).toHaveCount(0);
    await page.locator(".photo-tile__download").click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("link", { name: /Als Datei herunterladen/ })).toBeVisible();
    await dialog.getByRole("button", { name: /In „Fotos“ sichern/ }).click();
    await expect(dialog).toHaveCount(0);
    expect(await page.evaluate(() => (window as unknown as { shared: string[][] }).shared)).toEqual([
      ["test.jpg image/jpeg"],
    ]);
    await context.close();
  });

  test("photo cannot be fetched: only the plain link", async ({ browser }) => {
    const { context, page } = await open(browser, UA.safari);
    await page.route(/X-Amz-Signature/, (route) =>
      route.request().resourceType() === "fetch" ? route.abort() : route.continue(),
    );
    await page.locator(".photo-tile__download").click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("Laden Sie das Foto als Datei herunter.");
    await expect(dialog.getByRole("link", { name: /Als Datei herunterladen/ })).toBeVisible();
    await expect(dialog.getByRole("button", { name: /Fotos/ })).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await context.close();
  });

  test("dialog keeps the focus, returns it and fits a short screen", async ({ browser }) => {
    const { context, page } = await open(browser, UA.android);
    await page.setViewportSize({ width: 640, height: 240 });
    const opener = page.locator("header a.btn[href$='/download']");
    await opener.focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog");
    const close = dialog.getByRole("button", { name: "Schließen" });
    const start = dialog.getByRole("link", { name: /ZIP herunterladen/ });
    for (const [key, target] of [
      ["Tab", close],
      ["Tab", start],
      ["Tab", close],
      ["Shift+Tab", start],
    ] as const) {
      await page.keyboard.press(key);
      await expect(target).toBeFocused();
      await expect(target).toBeInViewport({ ratio: 1 });
    }
    await page.keyboard.press("Escape");
    await expect(opener).toBeFocused();
    await context.close();
  });

  test("the ZIP dialog closes once the download starts", async ({ browser }) => {
    const { context, page } = await open(browser, UA.android);
    await page.locator("header a.btn[href$='/download']").click();
    const dialog = page.getByRole("dialog");
    const download = page.waitForEvent("download");
    await dialog.getByRole("link", { name: /ZIP herunterladen/ }).click();
    await (await download).cancel();
    await expect(dialog).toHaveCount(0);
    await context.close();
  });

  for (const width of [360, 412]) {
    test(`Android at ${width}px: the ZIP button explains first`, async ({ browser }) => {
      const { context, page } = await open(browser, UA.android, { width });
      await page.locator("header a.btn[href$='/download']").click();
      const dialog = page.getByRole("dialog");
      await expect(dialog).toContainText("Extrahieren");
      await expect(dialog.getByRole("link", { name: /ZIP herunterladen/ })).toHaveAttribute(
        "href",
        /\/download$/,
      );
      expect(await scrollsSideways(page)).toBe(false);
      await context.close();
    });
  }

  test("desktop: plain download links, no dialog", async ({ browser }) => {
    const { context, page } = await open(browser, UA.desktop, { width: 1280, phone: false });
    await expect(page.locator(".inapp-hint")).toHaveCount(0);
    for (const link of [".photo-tile__download", "header a.btn[href$='/download']"]) {
      await page.locator(".photo-tile").hover();
      const download = page.waitForEvent("download");
      await page.locator(link).click();
      await (await download).cancel();
      await expect(page.getByRole("dialog")).toHaveCount(0);
    }
    await context.close();
  });
});

// ---------------------------------------------------------------------------
// Password-protected gallery (#860)
// ---------------------------------------------------------------------------

test.describe("password-protected gallery", () => {
  test.skip(!FRONTEND_URL, "FRONTEND_URL not set (frontend container not running)");

  const NAME = "Passwort-Galerie";
  const PASSWORD = "e2e-summer-2026";
  let lockedId: number;
  let lockedUuid: string;

  test.beforeAll(async ({ request }) => {
    const created = await request.post(`${API}/libraries`, {
      headers: bearer(token),
      data: { name: NAME },
    });
    expect(created.status()).toBe(201);
    const lib = await created.json();
    lockedId = lib.id;
    lockedUuid = lib.uuid;
    const patch = await request.patch(`${API}/libraries/${lockedId}`, {
      headers: bearer(token),
      data: { password: PASSWORD },
    });
    expect(patch.status()).toBe(200);
    expect((await patch.json()).has_password).toBe(true);
  });

  test.afterAll(async ({ request }) => {
    if (lockedId) {
      await request.delete(`${API}/libraries/${lockedId}`, { headers: bearer(token) });
    }
  });

  test("asks for the password once per browser session", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 800 });
    await page.goto(`${FRONTEND_URL}/library/${lockedUuid}`);
    const password = page.locator("#gallery-password");
    await expect(password).toBeVisible();
    await expect(page.getByText(NAME)).toHaveCount(0);
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);

    // One wrong attempt only: the counter is shared per gallery and IP
    await password.fill("not-the-password");
    await password.press("Enter");
    await expect(page.getByRole("alert")).toHaveText("Das Passwort ist falsch");

    await password.fill(PASSWORD);
    await password.press("Enter");
    await expect(page.locator("header .app-bar__title")).toHaveText(NAME);

    await page.reload();
    await expect(page.locator("header .app-bar__title")).toHaveText(NAME);
    await expect(password).toHaveCount(0);
  });
});
