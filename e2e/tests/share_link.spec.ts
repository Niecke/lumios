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
import { test, expect, type APIRequestContext, type Page } from "@playwright/test";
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
