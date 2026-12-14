import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

// Phone-viewport layout spec: every route must fit a 375 px screen with no
// sideways scrolling. It is the red/green driver for the phone-layout fixes.
// Don't use `isMobile` here: Firefox does not support it.

const PHONE = { width: 375, height: 812 };
// Real paths from src/config/routes.ts.
const PATHS = {
  home: "/",
  history: "/history",
  historyDetail: (id: number) => `/history/${id}`,
  reviewDetail: (id: number) => `/review/${id}`,
  encodeLibrary: "/encodes",
  contribute: "/contribute",
};
// The BUTTON that opens the phone menu (the sheet, `sv-mobile-menu`, only exists while open).
const MOBILE_MENU = "sv-menu-btn";
// Routes still broken on phone. Each fix task removes its name; test.fail() then forces it.
const KNOWN_BROKEN = new Set<string>([]);

test.use({ viewport: PHONE });

type Job = { id: number; state: string };

async function listJobs(request: APIRequestContext): Promise<Job[]> {
  const res = await request.get("/api/jobs");
  expect(res.ok()).toBeTruthy();
  const body = await res.json();
  return Array.isArray(body) ? body : body.jobs;
}

async function insertDisc(
  request: APIRequestContext,
  data: Record<string, unknown>,
): Promise<number> {
  const res = await request.post("/api/simulate/insert-disc", { data });
  expect(res.ok()).toBeTruthy();
  const { job_id } = (await res.json()) as { job_id: number };
  expect(typeof job_id).toBe("number");
  return job_id;
}

async function waitForState(request: APIRequestContext, id: number, states: string[]) {
  await expect
    .poll(async () => (await listJobs(request)).find((j) => j.id === id)?.state ?? "", {
      timeout: 90_000,
    })
    .toMatch(new RegExp(`^(${states.join("|")})$`));
}

async function failedJob(request: APIRequestContext): Promise<number> {
  const id = await insertDisc(request, {
    volume_label: "INCEPTION_2010",
    content_type: "movie",
    simulate_ripping: false,
  });
  const res = await request.post(`/api/simulate/fail-job/${id}?reason=disc+unreadable`);
  expect(res.ok()).toBeTruthy();
  await waitForState(request, id, ["failed"]);
  return id;
}

// Parks a TV disc in review through the simulator's force_review_needed path
// (the same one e2e/fixtures/disc-scenarios.ts uses). A reason without
// "unreadable" keeps detected_title, so the review page shows the TV branch
// rather than the name prompt.
async function reviewJob(request: APIRequestContext): Promise<number> {
  const id = await insertDisc(request, {
    volume_label: "ARRESTED_DEVELOPMENT_S1D1",
    content_type: "tv",
    detected_title: "Arrested Development",
    detected_season: 1,
    simulate_ripping: false,
    force_review_needed: true,
    review_reason: "Low-confidence episode matches need a review",
    // Resolved identity, so a TMDB key stored by another spec can't put the identify gate in front of the panes.
    tmdb_id: 100001,
  });
  await waitForState(request, id, ["review_needed"]);
  return id;
}

async function expectFitsPhone(page: Page) {
  const r = await page.evaluate(() => {
    const vw = document.documentElement.clientWidth;
    const describe = (el: Element) => {
      const tid = el.getAttribute("data-testid");
      const cls =
        typeof el.className === "string" ? el.className.split(/\s+/).slice(0, 3).join(".") : "";
      const box = el.getBoundingClientRect();
      return `${el.tagName.toLowerCase()}${tid ? `[data-testid=${tid}]` : ""}${cls ? "." + cls : ""} left=${Math.round(box.left)} right=${Math.round(box.right)}`;
    };
    const offenders: string[] = [];
    for (const el of Array.from(document.querySelectorAll("#root *"))) {
      const box = el.getBoundingClientRect();
      if (box.width === 0 || box.height === 0) continue;
      if (box.right <= vw + 1 && box.left >= -1) continue;
      let p: Element | null = el;
      let excused = false;
      while (p && p.id !== "root") {
        const cs = getComputedStyle(p);
        if (cs.position === "fixed" || (p !== el && cs.overflowX !== "visible")) {
          excused = true;
          break;
        }
        p = p.parentElement;
      }
      if (!excused) offenders.push(describe(el));
    }
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      offenders: offenders.slice(0, 15),
    };
  });
  expect(r.offenders, `elements past the screen edge:\n${r.offenders.join("\n")}`).toEqual([]);
  expect(r.scrollWidth).toBeLessThanOrEqual(r.innerWidth);
}

async function shoot(page: Page, name: string) {
  await page.screenshot({
    path: `e2e-screenshots/phone-${test.info().project.name}-${name}.png`,
    fullPage: true,
  });
}

// Only the dashboard (App.tsx) renders SvTopBar; history, review, encodes and
// contribute render SvPageHeader as their only top chrome. Wait for either.
async function settle(page: Page) {
  await expect(page.locator("#root")).not.toBeEmpty();
  await expect(
    page.locator("[data-testid='sv-topbar'], [data-testid='sv-page-header']").first(),
  ).toBeVisible();
}

test.describe("Phone layout (375x812)", () => {
  test.beforeEach(async ({ request }) => {
    await request.delete("/api/simulate/reset-all-jobs");
  });

  test("dashboard, empty", async ({ page }) => {
    test.fail(KNOWN_BROKEN.has("dashboard-empty"), "phone fix pending");
    await page.goto(PATHS.home);
    await settle(page);
    await expectFitsPhone(page);
    await shoot(page, "dashboard-empty");
  });

  test("dashboard with jobs", async ({ page, request }) => {
    test.fail(KNOWN_BROKEN.has("dashboard-jobs"), "phone fix pending");
    await insertDisc(request, {
      volume_label: "ARRESTED_DEVELOPMENT_S1D1",
      content_type: "tv",
      simulate_ripping: true,
    });
    await insertDisc(request, {
      drive_id: "F:",
      volume_label: "INCEPTION_2010",
      content_type: "movie",
      simulate_ripping: true,
    });
    await page.goto(PATHS.home);
    await settle(page);
    await expect(page.getByTestId("sv-dashboard-grid")).toBeVisible();
    await expectFitsPhone(page);
    await shoot(page, "dashboard-jobs");
  });

  test("top bar controls fit and are tappable", async ({ page }) => {
    test.fail(KNOWN_BROKEN.has("topbar-tap"), "phone fix pending");
    await page.goto(PATHS.home);
    await settle(page);
    const menu = page.getByTestId(MOBILE_MENU);
    await expect(menu).toBeVisible();
    const box = await menu.boundingBox();
    expect(box).not.toBeNull();
    if (!box) return;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(PHONE.width);
    expect(box.width).toBeGreaterThanOrEqual(44);
    expect(box.height).toBeGreaterThanOrEqual(44);
    // The sheet's controls are touch targets too.
    await menu.click();
    const sheet = page.getByTestId("sv-mobile-menu");
    await expect(sheet).toBeVisible();
    for (const target of await sheet.locator("a, button").all()) {
      const b = await target.boundingBox();
      expect(b, "sheet control has a box").not.toBeNull();
      if (b) expect(b.height, "sheet control height").toBeGreaterThanOrEqual(44);
    }
  });

  test("history list", async ({ page, request }) => {
    test.fail(KNOWN_BROKEN.has("history"), "phone fix pending");
    await failedJob(request);
    await page.goto(PATHS.history);
    await settle(page);
    // On a phone the stats rail stacks below the list instead of squeezing it.
    await expect(page.getByTestId("sv-history-stats-rail")).toBeVisible();
    const list = await page.getByTestId("sv-history-main").boundingBox();
    const rail = await page.getByTestId("sv-history-stats-rail").boundingBox();
    expect(list && rail).toBeTruthy();
    if (list && rail) expect(rail.y).toBeGreaterThanOrEqual(list.y + list.height - 1);
    await expectFitsPhone(page);
    await shoot(page, "history");
  });

  test("history detail", async ({ page, request }) => {
    test.fail(KNOWN_BROKEN.has("history-detail"), "phone fix pending");
    const id = await failedJob(request);
    await page.goto(PATHS.historyDetail(id));
    await settle(page);
    await expectFitsPhone(page);
    await shoot(page, "history-detail");
  });

  test("sticky page header stays below the top bar when scrolled", async ({ page, request }) => {
    test.fail(KNOWN_BROKEN.has("header-overlap"), "phone fix pending");
    await failedJob(request);
    await page.goto(PATHS.history);
    await settle(page);
    const header = page.getByTestId("sv-page-header").first();
    test.skip((await header.count()) === 0, "history has no SvPageHeader");
    await page.mouse.wheel(0, 800);
    await page.waitForTimeout(200);
    const head = await header.boundingBox();
    expect(head).toBeTruthy();
    if (!head) return;
    const topbar = page.getByTestId("sv-topbar");
    if ((await topbar.count()) === 0) {
      // No SvTopBar on this route: the page header is the only sticky chrome,
      // so it must stay pinned at the very top, not slide away or leave a gap.
      expect(Math.abs(head.y)).toBeLessThanOrEqual(1);
      return;
    }
    const bar = await topbar.boundingBox();
    expect(bar).toBeTruthy();
    if (bar) expect(head.y).toBeGreaterThanOrEqual(bar.y + bar.height - 1);
  });

  test("review detail: panes switch and fit", async ({ page, request }) => {
    test.fail(KNOWN_BROKEN.has("review"), "phone fix pending");
    const id = await reviewJob(request);
    await page.goto(PATHS.reviewDetail(id));
    await settle(page);
    await expect(page.getByTestId("review-tab-titles")).toBeVisible();
    await expect(page.getByTestId("review-pane-titles")).toBeVisible();
    await expectFitsPhone(page);
    await shoot(page, "review-titles");
    await page.getByTestId("review-tab-inspector").click();
    await expect(page.getByTestId("review-pane-inspector")).toBeVisible();
    await expect(page.getByTestId("review-pane-titles")).toBeHidden();
    await expectFitsPhone(page);
    await shoot(page, "review-inspector");
  });

  test("settings wizard", async ({ page }) => {
    test.fail(KNOWN_BROKEN.has("settings"), "phone fix pending");
    await page.goto(PATHS.home);
    await settle(page);
    const visibleSettings = page.getByTestId("sv-settings-btn").filter({ visible: true });
    if ((await visibleSettings.count()) === 0) await page.getByTestId(MOBILE_MENU).click();
    await page.getByTestId("sv-settings-btn").filter({ visible: true }).first().click();
    await expect(page.locator(".settings-main, .wizard-grid").first()).toBeVisible();
    await expectFitsPhone(page);
    await shoot(page, "settings");
    const input = page
      .locator(".settings-main input[type='text'], .settings-main input:not([type])")
      .first();
    if ((await input.count()) > 0) {
      const size = await input.evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
      expect(size, "iOS zooms on focus below 16px").toBeGreaterThanOrEqual(16);
    }
  });

  test("encode library", async ({ page }) => {
    test.fail(KNOWN_BROKEN.has("encode"), "phone fix pending");
    await page.goto(PATHS.encodeLibrary);
    await settle(page);
    await expectFitsPhone(page);
    await shoot(page, "encode-library");
  });

  test("contribute (when enabled)", async ({ page }) => {
    test.fail(KNOWN_BROKEN.has("contribute"), "phone fix pending");
    await page.goto(PATHS.contribute);
    await settle(page);
    test.skip(!page.url().endsWith(PATHS.contribute), "contribute route gated off");
    await expectFitsPhone(page);
    await shoot(page, "contribute");
  });
});
