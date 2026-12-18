import { test, expect } from "@playwright/test";

const stamp = "2026-12-02T18:00:00Z";
const run = {
  id: "run-1",
  repository_id: "repo-1",
  state: "running",
  origin: "scheduled",
  reason: null,
  requested_at: stamp,
  started_at: stamp,
  finished_at: null,
  progress: { stage: "packages" },
  job_name: "repokiln-debian-13-test",
  attempts: [
    {
      id: "attempt-1",
      pod_name: "sync-test",
      state: "Running",
      reason: null,
      log_status: "streaming",
      exit_code: null,
    },
  ],
};
const repository = {
  id: "repo-1",
  key: "debian-13",
  name: "debian-13",
  kind: "apt",
  archived: false,
  observed_at: stamp,
  last_success: stamp,
  observation_stale: false,
  content_status: "previous_sync_succeeded",
  conflict: null,
  can_trigger: true,
  active_run: null,
  latest_run: run,
  storage: {
    usage: {
      measured_at: stamp,
      data: {
        status: "complete",
        published: { allocated_bytes: 1073741824, files: 10 },
        attributable_allocated_bytes: 1073741824,
      },
    },
  },
  config: {
    url: "https://debian.example.com",
    schedule: "0 */6 * * *",
    timeZone: "Etc/UTC",
    manualTriggerEnabled: true,
    storage: {},
  },
};
async function routes(page: any) {
  await page.route("**/auth/options", (route: any) =>
    route.fulfill({ json: { localEnabled: false, oidcEnabled: true } }),
  );
  await page.route("**/api/v1/**", async (route: any) => {
    const url = new URL(route.request().url());
    let data: any;
    if (url.pathname.endsWith("/me"))
      data = { name: "Test operator", roles: ["operator"], csrf: "test-csrf" };
    else if (url.pathname.endsWith("/controller"))
      data = { stale: false, coverage_start: stamp };
    else if (url.pathname.endsWith("/logs/stream"))
      return route.fulfill({
        contentType: "text/event-stream",
        body: 'id: 1\ndata: {"id":1,"attempt_id":"attempt-1","content":"<script>alert(1)</script> package download complete\\n"}\n\n',
      });
    else if (url.pathname === "/api/v1/repositories")
      data = { items: [repository], next_offset: null };
    else if (url.pathname === "/api/v1/repositories/repo-1") data = repository;
    else if (url.pathname === "/api/v1/runs/run-1") data = run;
    else if (
      [
        "/revisions",
        "/storage/history",
        "/packages",
        "/download-credentials",
        "/incidents",
        "/storage-targets",
      ].some((value) => url.pathname.endsWith(value))
    )
      data = { items: [] };
    else data = { items: [run], next_offset: null };
    return route.fulfill({ json: data });
  });
}

test("overview, repository history and escaped active logs", async ({
  page,
}) => {
  await routes(page);
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Repositories", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "debian-13", exact: true }),
  ).toBeVisible();
  await page.getByRole("heading", { name: "debian-13", exact: true }).click();
  await expect(
    page.getByRole("dialog", { name: "Repository details" }),
  ).toBeVisible();
  await expect(
    page.getByRole("region", { name: "Current storage usage" }),
  ).toContainText("1.0 GiB");
  await expect(
    page.getByRole("heading", { name: "Storage history" }),
  ).toHaveCount(0);
  await page
    .getByRole("dialog", { name: "Repository details" })
    .getByRole("button", { name: /running.*→/ })
    .click();
  await expect(
    page.getByRole("dialog", { name: "Sync details" }),
  ).toBeVisible();
  await expect(page.getByLabel("Sync log output")).toContainText(
    "<script>alert(1)</script>",
  );
  await expect(page.getByText("Current stage: packages")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("dialog", { name: "Sync details" }),
  ).not.toBeVisible();
  await page.screenshot({
    path: "/tmp/repokiln-webapp-dashboard.png",
    fullPage: true,
  });
});

test("overlap rejection is visible without queueing", async ({ page }) => {
  await routes(page);
  await page.route("**/api/v1/repositories/repo-1/sync", (route) =>
    route.fulfill({
      status: 409,
      json: {
        detail: {
          reason:
            "A sync is already pending or running; request was not queued",
        },
      },
    }),
  );
  await page.goto("/");
  await page.getByRole("heading", { name: "debian-13", exact: true }).click();
  await page.getByRole("button", { name: "Trigger sync ↗" }).click();
  await expect(
    page.getByRole("dialog", { name: "Repository details" }).getByRole("alert"),
  ).toContainText("not queued");
});

test("operators can cancel an active sync after confirming", async ({
  page,
}) => {
  await routes(page);
  let current: any = { ...run, can_cancel: true };
  let cancelHeaders: Record<string, string> | null = null;
  await page.route("**/api/v1/runs/run-1", (route) =>
    route.fulfill({ json: current }),
  );
  await page.route("**/api/v1/runs/run-1/cancel", (route) => {
    cancelHeaders = route.request().headers();
    current = {
      ...run,
      can_cancel: false,
      cancel_requested_at: stamp,
      cancel_requested_by: "operator",
    };
    return route.fulfill({
      status: 202,
      json: { id: "run-1", state: "running", statusUrl: "/api/v1/runs/run-1" },
    });
  });
  await page.goto("/");
  await page.getByRole("heading", { name: "debian-13", exact: true }).click();
  await page
    .getByRole("dialog", { name: "Repository details" })
    .getByRole("button", { name: /running.*→/ })
    .click();
  const dialog = page.getByRole("dialog", { name: "Sync details" });
  // Declining the confirmation sends nothing.
  page.once("dialog", (d) => d.dismiss());
  await dialog.getByRole("button", { name: "Cancel sync" }).click();
  expect(cancelHeaders).toBeNull();
  page.once("dialog", (d) => d.accept());
  await dialog.getByRole("button", { name: "Cancel sync" }).click();
  await expect(dialog.getByRole("status")).toContainText(
    "Cancellation requested",
  );
  expect(cancelHeaders!["x-csrf-token"]).toBe("test-csrf");
  await expect(dialog.getByRole("button", { name: "Cancel sync" })).toHaveCount(
    0,
  );
});

test("unauthenticated users see the identity provider sign-in", async ({
  page,
}) => {
  await page.route("**/auth/options", (route) =>
    route.fulfill({ json: { localEnabled: false, oidcEnabled: true } }),
  );
  await page.route("**/api/v1/me", (route) =>
    route.fulfill({ status: 401, json: { detail: "Authentication required" } }),
  );
  await page.goto("/");
  await expect(
    page.getByRole("link", { name: /Sign in with SSO/ }),
  ).toHaveAttribute("href", "/auth/login");
});

test("hosted inventory and one-time credential creation", async ({ page }) => {
  await routes(page);
  const hosted = {
    ...repository,
    can_publish: true,
    can_manage_credentials: true,
    config: {
      ...repository.config,
      mode: "hosted",
      access: { enabled: true, mode: "managedTokens" },
    },
  };
  await page.route("**/api/v1/repositories", (route) =>
    route.fulfill({ json: { items: [hosted], next_cursor: null } }),
  );
  await page.route("**/api/v1/repositories/repo-1", (route) =>
    route.fulfill({ json: hosted }),
  );
  await page.route("**/api/v1/repositories/repo-1/packages", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: "artifact",
            name: "company-package",
            version: "1.0",
            architecture: "amd64",
            size: 42,
            state: "staged",
            sha256: "a".repeat(64),
          },
        ],
        next_cursor: null,
      },
    }),
  );
  let created = false;
  await page.route("**/api/v1/download-credentials", (route) => {
    if (route.request().method() === "POST") {
      expect(route.request().postDataJSON().repositories).toEqual(["repo-1"]);
      created = true;
      return route.fulfill({
        status: 201,
        json: { username: "credential-fixture", secret: "one-time-fixture" },
      });
    }
    return route.fulfill({ json: { items: [] } });
  });
  await page.goto("/");
  await page.getByRole("heading", { name: "debian-13", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Custom packages" }),
  ).toBeVisible();
  await expect(
    page.getByRole("row").filter({ hasText: "company-package" }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Publish generation" }),
  ).toBeEnabled();
  await page.getByLabel("Name", { exact: true }).fill("test machine");
  await page.getByRole("button", { name: "Create credential" }).click();
  await expect(
    page.getByText("Copy this credential now. It will not be shown again."),
  ).toBeVisible();
  expect(created).toBe(true);
  await expect(page.locator(".credential-reveal pre")).toContainText(
    "one-time-fixture",
  );
  await page.getByRole("button", { name: "Dismiss secret" }).click();
  await expect(page.locator(".credential-reveal")).toHaveCount(0);
});

test("local-only login requires initial password change before the dashboard", async ({
  page,
}) => {
  await routes(page);
  let signedIn = false,
    changed = false;
  await page.route("**/auth/options", (route) =>
    route.fulfill({ json: { localEnabled: true, oidcEnabled: false } }),
  );
  await page.route("**/api/v1/me", (route) =>
    signedIn
      ? route.fulfill({
          json: {
            name: "admin",
            roles: ["administrator"],
            csrf: "local-test-csrf",
            auth_method: "local",
            must_change_password: !changed,
          },
        })
      : route.fulfill({
          status: 401,
          json: { detail: "Authentication required" },
        }),
  );
  await page.route("**/auth/local/login", (route) => {
    expect(route.request().postDataJSON().username).toBe("admin");
    signedIn = true;
    return route.fulfill({
      json: { authenticated: true, must_change_password: true },
    });
  });
  await page.route("**/auth/local/password", (route) => {
    expect(route.request().headers()["x-csrf-token"]).toBe("local-test-csrf");
    expect(route.request().postDataJSON().new_password).toBe(
      "replacement-fixture-password",
    );
    changed = true;
    return route.fulfill({ json: { changed: true } });
  });
  await page.goto("/");
  await expect(
    page.getByRole("link", { name: /Sign in with SSO/ }),
  ).toHaveCount(0);
  await page
    .getByLabel("Password", { exact: true })
    .fill("temporary-fixture-password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Change your initial password" }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Repositories", exact: true }),
  ).toHaveCount(0);
  await page
    .getByLabel("Current password", { exact: true })
    .fill("temporary-fixture-password");
  await page
    .getByLabel("New password", { exact: true })
    .fill("replacement-fixture-password");
  await page
    .getByLabel("Confirm new password", { exact: true })
    .fill("replacement-fixture-password");
  await page.getByRole("button", { name: "Save password" }).click();
  await expect(
    page.getByRole("heading", { name: "Repositories", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Change password", exact: true }),
  ).toBeVisible();
});

test("storage shows individual repository usage within a shared filesystem", async ({
  page,
}) => {
  await routes(page);
  const sample = (bytes: number, files: number, extra = {}) => ({
    measured_at: stamp,
    data: {
      status: "complete",
      published: { allocated_bytes: bytes, files },
      attributable_allocated_bytes: bytes,
      ...extra,
    },
  });
  await page.route("**/api/v1/storage-targets", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: "shared",
            type: "nfs",
            capacity: {
              measured_at: stamp,
              data: {
                status: "complete",
                capacity: {
                  total: 536870912000,
                  used: 134217728000,
                  available: 402653184000,
                },
              },
            },
            independent_capacity_verified: false,
            repositories: [
              {
                id: "repo-1",
                name: "debian-13",
                usage: sample(121332826112, 68848),
              },
              {
                id: "repo-2",
                name: "docker-debian-13",
                usage: sample(12670153523, 879, {
                  last_observation_status: "unavailable",
                }),
              },
              { id: "repo-3", name: "not-scanned", usage: null },
            ],
          },
        ],
      },
    }),
  );
  await page.goto("/");
  await page
    .getByRole("navigation")
    .getByRole("button", { name: /Storage/ })
    .click();
  await expect(
    page.getByRole("heading", { name: "Storage usage" }),
  ).toBeVisible();
  const debian = page.getByRole("row").filter({
    has: page.getByRole("rowheader", { name: "debian-13", exact: true }),
  });
  await expect(debian).toContainText("113.0 GiB");
  await expect(debian).toContainText("68,848");
  const docker = page.getByRole("row").filter({
    has: page.getByRole("rowheader", {
      name: "docker-debian-13",
      exact: true,
    }),
  });
  await expect(docker).toContainText("11.8 GiB");
  await expect(docker).toContainText(
    "Latest scan unavailable; showing last successful scan",
  );
  await expect(
    page.getByRole("row").filter({ hasText: "not-scanned" }),
  ).toContainText("Not measured");
  await expect(page.getByRole("meter")).toHaveCount(1);
  await expect(
    page.getByRole("columnheader", { name: "History", exact: true }),
  ).toHaveCount(0);
});

test("settings shows disabled Helm fields and only reads configuration", async ({
  page,
}) => {
  await routes(page);
  const requests: string[] = [];
  await page.route("**/api/v1/settings", (route) => {
    requests.push(route.request().method());
    return route.fulfill({
      json: {
        managed_by: "Helm / GitOps",
        deployment_metadata_available: true,
        sections: [
          {
            id: "deployment",
            title: "Deployment",
            fields: [
              { key: "chartVersion", label: "Chart version", value: "0.9.1" },
            ],
          },
          {
            id: "proxy",
            title: "Sync proxy",
            description: "Global sync proxy",
            repository_id: null,
            fields: [
              {
                key: "proxy.httpsProxy",
                label: "HTTPS proxy",
                value: "http://192.168.5.1:3128",
              },
              {
                key: "proxy.noProxy",
                label: "NO_PROXY bypass list",
                value: "localhost,.svc",
              },
            ],
          },
          {
            id: "operations",
            title: "Measurements and retention",
            fields: [
              {
                key: "storage.usageSeconds",
                label: "Repository scan interval (seconds)",
                value: 3600,
              },
            ],
          },
          {
            id: "repository:repo-1",
            title: "debian-13",
            repository_id: "repo-1",
            fields: [
              {
                key: "trigger.enabled",
                label: "Manual sync enabled",
                value: true,
              },
            ],
          },
        ],
      },
    });
  });
  await page.goto("/");
  await page.getByRole("button", { name: /Settings/ }).click();
  await expect(
    page.getByRole("heading", { name: "Deployment settings" }),
  ).toBeVisible();
  await expect(page.getByLabel("HTTPS proxy", { exact: true })).toBeHidden();
  await expect(page.getByLabel("Chart version", { exact: true })).toBeHidden();
  await page.getByText("Deployment", { exact: true }).click();
  await expect(page.getByLabel("Chart version", { exact: true })).toBeVisible();
  const deploymentSummary = page
    .locator("summary")
    .filter({ hasText: "Deployment" });
  await deploymentSummary.focus();
  await deploymentSummary.press("Enter");
  await expect(page.getByLabel("Chart version", { exact: true })).toBeHidden();
  await page.getByText("Sync proxy", { exact: true }).click();
  await expect(page.getByLabel("HTTPS proxy", { exact: true })).toHaveValue(
    "http://192.168.5.1:3128",
  );
  await expect(page.getByLabel("HTTPS proxy", { exact: true })).toBeDisabled();
  await page.getByText("Measurements and retention", { exact: true }).click();
  await expect(
    page.getByLabel("Repository scan interval (seconds)", { exact: true }),
  ).toHaveValue("3600");
  await page.locator("summary").filter({ hasText: "debian-13" }).click();
  await expect(
    page.getByLabel("Manual sync enabled", { exact: true }),
  ).toHaveValue("Enabled");
  await expect(page.getByText(/These settings are read-only/)).toBeVisible();
  expect(requests.length).toBeGreaterThan(0);
  expect(requests.every((method) => method === "GET")).toBe(true);
  await page.getByRole("button", { name: "↻ Refresh", exact: true }).click();
  await expect(page.getByLabel("HTTPS proxy", { exact: true })).toBeVisible();
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({
    path: "/tmp/repokiln-charcoal-settings-desktop.png",
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByLabel("HTTPS proxy", { exact: true })).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "/tmp/repokiln-charcoal-settings-mobile.png",
    fullPage: true,
  });
});

test("Helm bootstrap greys credential controls and leaves publishing available with a blank schedule", async ({
  page,
}) => {
  await routes(page);
  const hosted = {
    ...repository,
    can_publish: true,
    can_manage_credentials: true,
    config: {
      ...repository.config,
      mode: "hosted",
      schedule: "",
      bootstrap: { enabled: true, revision: "1" },
      access: { enabled: true, mode: "managedTokens" },
    },
  };
  await page.route("**/api/v1/repositories", (route) =>
    route.fulfill({ json: { items: [hosted], next_cursor: null } }),
  );
  await page.route("**/api/v1/repositories/repo-1", (route) =>
    route.fulfill({ json: hosted }),
  );
  await page.route("**/api/v1/download-credentials", (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: "helm-publisher",
            name: "ci-publisher-helm",
            purpose: "publish",
            repositories: ["repo-1"],
            expires_at: "2027-12-01T00:00:00Z",
            revoked_at: null,
            managed_by: "helm",
          },
        ],
      },
    }),
  );
  await page.goto("/");
  await page.getByRole("heading", { name: "debian-13", exact: true }).click();
  await expect(page.getByText(/Credentials are managed by Helm/)).toBeVisible();
  await expect(page.getByLabel("Name", { exact: true })).toBeDisabled();
  await expect(
    page.getByRole("button", { name: "Create credential" }),
  ).toBeDisabled();
  await expect(
    page.getByRole("button", { name: "Revoke", exact: true }),
  ).toBeDisabled();
  await expect(
    page.getByRole("button", { name: "Publish generation" }),
  ).toBeEnabled();
  await expect(
    page
      .getByRole("dialog")
      .locator("dl.details")
      .first()
      .locator("div")
      .filter({ has: page.getByText("Schedule", { exact: true }) })
      .locator("dd"),
  ).toHaveText("");
  await expect(page.getByRole("dialog")).not.toContainText("0 0 1 1 *");
});

test("replica checkbox assignments require a protected destination and save a revision", async ({
  page,
}) => {
  await page.clock.install();
  await routes(page);
  await page.route("**/api/v1/me", (route) =>
    route.fulfill({
      json: {
        name: "Administrator",
        roles: ["administrator"],
        csrf: "replica-csrf",
      },
    }),
  );
  let selected: string[] = [];
  let revision = 1;
  let loads = 0;
  await page.route("**/api/v1/replication", (route) => {
    loads++;
    return route.fulfill({
      json: {
        role: "primary",
        repositories: [
          {
            id: "private",
            name: "private-debian",
            source: "private",
            kind: "apt",
            private: true,
            enabled: true,
          },
          {
            id: "public",
            name: "debian-13",
            source: "debian-13",
            kind: "apt",
            private: false,
            enabled: true,
          },
        ],
        peers: [
          {
            id: "peer-a",
            name: "Site A",
            enabled: true,
            revision,
            last_seen: stamp,
            connected: true,
            public_url: "https://replica.example.com",
            slots: [{ source: "debian-13", kind: "apt", protected: false }],
            assignments: selected,
            desired: [],
            reports: {
              "debian-13": { state: "pending", bytes: null, files: null },
            },
          },
          {
            id: "peer-b",
            name: "Site B",
            enabled: false,
            revision: 1,
            last_seen: null,
            connected: false,
            public_url: "",
            slots: [],
            assignments: [],
            desired: [],
            reports: {},
          },
        ],
      },
    });
  });
  await page.route("**/api/v1/replication/peers/peer-a", async (route) => {
    expect(route.request().method()).toBe("PUT");
    expect(route.request().headers()["x-csrf-token"]).toBe("replica-csrf");
    const body = route.request().postDataJSON();
    expect(body.revision).toBe(1);
    selected = body.repositories;
    revision++;
    await route.fulfill({ json: { revision } });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "⇄ Replicas" }).click();
  const siteA = page
    .locator("details.replica-panel")
    .filter({ hasText: "Site A" });
  const siteB = page
    .locator("details.replica-panel")
    .filter({ hasText: "Site B" });
  await expect(siteA).toHaveJSProperty("open", false);
  await expect(siteB).toHaveJSProperty("open", false);
  await expect(siteA.locator("summary")).toContainText("Connected");
  await expect(siteB.locator("summary")).toContainText("Disabled");
  await expect(
    siteA.getByRole("button", { name: "Save assignments" }),
  ).toBeHidden();
  await siteA.locator("summary").focus();
  await page.keyboard.press("Enter");
  await expect(siteA).toHaveJSProperty("open", true);
  await expect(siteB).toHaveJSProperty("open", false);
  await siteB.locator("summary").click();
  await expect(siteA).toHaveJSProperty("open", true);
  await expect(siteB).toHaveJSProperty("open", true);
  await siteB.locator("summary").click();
  const privateRow = siteA
    .locator(".replica-assignment")
    .filter({ hasText: "private-debian" });
  await expect(privateRow.getByRole("checkbox")).toBeDisabled();
  await expect(privateRow).toContainText("Waiting for compatible destination");
  await siteA
    .locator(".replica-assignment")
    .filter({ hasText: "debian-13" })
    .getByRole("checkbox")
    .check();
  await expect(siteA.locator("summary")).toContainText("Unsaved changes");
  await siteA.locator("summary").click();
  await expect(siteA).toHaveJSProperty("open", false);
  await siteA.locator("summary").focus();
  await page.keyboard.press("Space");
  await page.clock.runFor(10001);
  await expect.poll(() => loads).toBeGreaterThan(1);
  await expect(siteA).toHaveJSProperty("open", true);
  await expect(siteB).toHaveJSProperty("open", false);
  await expect(
    siteA
      .locator(".replica-assignment")
      .filter({ hasText: "debian-13" })
      .getByRole("checkbox"),
  ).toBeChecked();
  await siteA.getByRole("button", { name: "Save assignments" }).click();
  await expect(
    siteA.getByRole("button", { name: "Save assignments" }),
  ).toBeDisabled();
  expect(selected).toEqual(["public"]);
  await expect(siteA.locator("summary")).not.toContainText("Unsaved changes");
  await expect(siteA.locator("summary")).toContainText("1 assigned");
  await page.screenshot({
    path: "test-results/replicas-collapsible-desktop.png",
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(siteA.locator("summary")).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "test-results/replicas-collapsible-mobile.png",
    fullPage: true,
  });
});

test("repository categories group cards and filter without hiding other category options", async ({
  page,
}) => {
  await routes(page);
  const repos = [
    { ...repository, category: "Stable" },
    {
      ...repository,
      id: "repo-2",
      key: "alpine-edge",
      name: "alpine-edge",
      category: "Unstable",
    },
    {
      ...repository,
      id: "repo-3",
      key: "custom",
      name: "custom",
      category: "",
    },
  ];
  const selected: (string | null)[] = [];
  await page.route(
    (url) => url.pathname === "/api/v1/repositories",
    (route) => {
      const category = new URL(route.request().url()).searchParams.get(
        "category",
      );
      selected.push(category);
      return route.fulfill({
        json: {
          items: repos.filter(
            (repo) => category === null || repo.category === category,
          ),
          categories: ["", "Stable", "Unstable"],
          next_cursor: null,
        },
      });
    },
  );
  await page.goto("/");
  await expect(
    page.getByRole("region", { name: "Stable repositories", exact: true }),
  ).toContainText("debian-13");
  await expect(
    page.getByRole("region", { name: "Unstable repositories", exact: true }),
  ).toContainText("alpine-edge");
  await expect(
    page.getByRole("region", {
      name: "Uncategorized repositories",
      exact: true,
    }),
  ).toContainText("custom");
  const filter = page.getByLabel("Repository category", { exact: true });
  await filter.selectOption("category:Unstable");
  await expect(
    page.getByRole("heading", { name: "alpine-edge", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "debian-13", exact: true }),
  ).toHaveCount(0);
  await expect(filter.locator("option")).toHaveCount(4);
  expect(selected).toContain("Unstable");
  await filter.selectOption("category:");
  await expect(
    page.getByRole("heading", { name: "custom", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "alpine-edge", exact: true }),
  ).toHaveCount(0);
  await filter.selectOption("category:Stable");
  await expect(
    page.getByRole("heading", { name: "debian-13", exact: true }),
  ).toBeVisible();
  await page.getByLabel("Search repositories").fill("not-a-repository");
  await expect(
    page.getByText("No repositories to show.", { exact: false }),
  ).toBeVisible();
  await page.getByLabel("Search repositories").fill("");
  await filter.selectOption("all");
  await expect(
    page.getByRole("region", { name: "Stable repositories", exact: true }),
  ).toBeVisible();
  await page.screenshot({
    path: "test-results/repository-categories-desktop.png",
    fullPage: true,
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(filter).toBeVisible();
  await expect(
    page.getByRole("region", { name: "Unstable repositories", exact: true }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.screenshot({
    path: "test-results/repository-categories-mobile.png",
    fullPage: true,
  });
});

test("Pacman mirrors show their format and retain manual sync controls", async ({
  page,
}) => {
  await routes(page);
  const arch = {
    ...repository,
    name: "archlinux",
    key: "archlinux",
    kind: "pacman",
    category: "Rolling release",
    config: { ...repository.config, url: "https://archlinux.example.com" },
  };
  await page.route(
    (url) => url.pathname === "/api/v1/repositories",
    (route) =>
      route.fulfill({
        json: {
          items: [arch],
          categories: ["Rolling release"],
          next_cursor: null,
        },
      }),
  );
  await page.route("**/api/v1/repositories/repo-1", (route) =>
    route.fulfill({ json: arch }),
  );
  await page.goto("/");
  const card = page.getByRole("button").filter({
    has: page.getByRole("heading", { name: "archlinux", exact: true }),
  });
  await expect(card).toContainText("PACMAN");
  await card.click();
  const details = page.getByRole("dialog", { name: "Repository details" });
  await expect(details).toContainText("PACMAN REPOSITORY");
  await expect(
    details.getByRole("button", { name: "Trigger sync ↗" }),
  ).toBeEnabled();
  await expect(
    details.getByRole("link", { name: "Open package mirror ↗" }),
  ).toHaveAttribute("href", "https://archlinux.example.com");
});

for (const [manualTriggerEnabled, text] of [
  [true, "Manual only"],
  [false, "Suspended"],
] as const) {
  test(`suspended mirrors show ${text} instead of their cron schedule`, async ({
    page,
  }) => {
    await routes(page);
    const suspended = {
      ...repository,
      config: { ...repository.config, suspend: true, manualTriggerEnabled },
    };
    await page.route(
      (url) => url.pathname === "/api/v1/repositories",
      (route) =>
        route.fulfill({ json: { items: [suspended], next_cursor: null } }),
    );
    await page.route("**/api/v1/repositories/repo-1", (route) =>
      route.fulfill({ json: suspended }),
    );
    await page.goto("/");
    const card = page.getByRole("button").filter({
      has: page.getByRole("heading", { name: "debian-13", exact: true }),
    });
    await expect(card.locator("footer")).toContainText(text);
    await expect(card).not.toContainText("0 */6 * * *");
    await card.click();
    const schedule = page
      .getByRole("dialog", { name: "Repository details" })
      .locator(".details div")
      .filter({ hasText: "Schedule" });
    await expect(schedule.locator("dd")).toHaveText(text);
  });
}

test("api keys: create a scoped key that never expires, then revoke it", async ({
  page,
}) => {
  await routes(page);
  const keys: any[] = [];
  let body: any = null;
  await page.route("**/api/v1/api-keys", (route) => {
    if (route.request().method() === "POST") {
      body = route.request().postDataJSON();
      expect(route.request().headers()["x-csrf-token"]).toBe("test-csrf");
      const key = {
        id: "key-1",
        name: body.name,
        owner: "subject",
        owner_name: "Test operator",
        role: body.role,
        repositories: body.repositories,
        created_at: stamp,
        expires_at: null,
        revoked_at: null,
        last_used_at: null,
      };
      keys.push(key);
      return route.fulfill({
        status: 201,
        json: { ...key, token: "rpka_key-1.one-time-secret" },
      });
    }
    return route.fulfill({ json: { items: keys } });
  });
  let revoked = false;
  await page.route("**/api/v1/api-keys/key-1/revoke", (route) => {
    revoked = true;
    keys[0] = { ...keys[0], revoked_at: stamp };
    return route.fulfill({ status: 204 });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "⚿ API keys" }).click();
  await expect(page.getByText("No API keys yet.")).toBeVisible();
  await page.getByLabel("Name", { exact: true }).fill("nightly-sync");
  await page.getByLabel("Expires").selectOption("never");
  await expect(page.getByText("works until it is revoked")).toBeVisible();
  await page
    .getByLabel("All repositories, including ones added later")
    .uncheck();
  await page
    .getByRole("group", { name: "Repositories" })
    .getByLabel("debian-13")
    .check();
  await page.getByRole("button", { name: "Create API key" }).click();
  await expect(page.locator(".credential-reveal pre").first()).toHaveText(
    "rpka_key-1.one-time-secret",
  );
  expect(body).toEqual({
    name: "nightly-sync",
    role: "operator",
    repositories: ["repo-1"],
    expires_in_days: null,
  });
  await expect(page.locator(".run-link")).toContainText("Expires never");
  await expect(page.locator(".run-link")).toContainText("debian-13");
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Revoke" }).click();
  await expect(page.locator(".run-link")).toContainText("Revoked");
  expect(revoked).toBe(true);
  await page.getByRole("button", { name: "Dismiss" }).click();
  await expect(page.locator(".credential-reveal")).toHaveCount(0);
});
