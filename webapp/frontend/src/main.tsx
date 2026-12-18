import { ReplicasPanel } from "./replicas";
import { version as appVersion } from "../package.json";
import { SettingsPanel } from "./settings";
import { ApiKeysPanel } from "./apikeys";
import { LocalLogin, ChangePassword, type AuthOptions } from "./authentication";
import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";
import { api, ApiError, date, bytes } from "./client";
import {
  HostedPanel,
  CredentialPanel,
  RevisionPanel,
  StoragePanel,
  CurrentStorage,
  IncidentPanel,
  RunEventsPanel,
} from "./panels";
import type { components } from "./api.generated";

type Run = components["schemas"]["RunView"] &
  Partial<
    Pick<
      components["schemas"]["RunDetail"],
      | "attempts"
      | "can_cancel"
      | "can_restore"
      | "last_activity"
      | "publication_status"
    >
  >;
type Attempt = components["schemas"]["AttemptView"];
type Repo = Omit<components["schemas"]["RepositoryView"], "storage"> & {
  storage: Record<string, Sample>;
};
type Sample = {
  measured_at: string;
  data: {
    status: string;
    published?: {
      allocated_bytes: number;
      apparent_bytes: number;
      files: number;
    };
    capacity?: { total: number; used: number; available: number };
    retention?: {
      status: string;
      pending_files: number | null;
      pending_apparent_bytes: number | null;
    };
    stale?: boolean;
    last_observation_status?: string;
  };
};
type User = components["schemas"]["IdentityView"];
type Chunk = { id: number; attempt_id: string; content: string };
const brandLogo = new URL("./assets/logo-banner.png", import.meta.url).href;
const label = (value: string) => value.replaceAll("_", " ");
// Suspended mirrors only sync on demand, so their cron string is not shown.
function scheduleText(
  config: Repo["config"],
  format: (schedule: string, timeZone: string) => string,
) {
  if ((config.mode ?? "mirror") === "mirror" && config.suspend)
    return config.manualTriggerEnabled ? "Manual only" : "Suspended";
  return config.schedule ? format(config.schedule, config.timeZone) : "";
}
function Badge({ state }: { state: string }) {
  return <span className={`badge ${state}`}>{label(state)}</span>;
}

function App() {
  const [user, setUser] = useState<User | null>(null),
    [auth, setAuth] = useState<"loading" | "login" | "ready">("loading");
  const [authOptions, setAuthOptions] = useState<AuthOptions | null>(null);
  const [passwordChange, setPasswordChange] = useState(false);
  const [settingsRefresh, setSettingsRefresh] = useState(0);
  const [category, setCategory] = useState<string | null>(null);
  const [categories, setCategories] = useState<string[]>([]);
  const repositoryFilter = useRef("");
  const [repos, setRepos] = useState<Repo[]>([]),
    [runs, setRuns] = useState<Run[]>([]),
    [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<Repo | null>(null),
    [job, setJob] = useState<Run | null>(null),
    [error, setError] = useState(""),
    [conflictRun, setConflictRun] = useState<string | null>(null);
  const deepLink = useRef(false);
  useEffect(() => {
    if (auth === "ready" && !deepLink.current) {
      deepLink.current = true;
      const id = new URLSearchParams(window.location.search).get("run");
      if (id && /^[0-9a-f-]{36}$/.test(id)) void openRun(id);
    }
  }, [auth]);
  const [view, setView] = useState<
      | "repositories"
      | "jobs"
      | "storage"
      | "incidents"
      | "settings"
      | "replicas"
      | "apikeys"
    >("repositories"),
    [search, setSearch] = useState(""),
    [busy, setBusy] = useState(false);
  const [controllerStale, setControllerStale] = useState(false),
    [coverage, setCoverage] = useState<string | null>(null);
  const [cursor, setCursor] = useState<string | null>(null),
    [archived, setArchived] = useState(false),
    [repoCursor, setRepoCursor] = useState<string | null>(null);
  const generation = useRef(0);
  const pages = useRef({ repos: false, runs: false });
  const merge = <T extends { id: string }>(head: T[], tail: T[]) =>
    Array.from(
      new Map(
        [
          ...head,
          ...tail.filter((item) => !head.some((row) => row.id === item.id)),
        ].map((item) => [item.id, item]),
      ).values(),
    ).slice(0, 500);
  useEffect(() => {
    if (!selected && !job) return;
    const previous = document.activeElement as HTMLElement | null;
    const dialog = document.querySelector(
      job ? ".log-dialog" : ".drawer",
    ) as HTMLElement | null;
    const controls = () =>
      Array.from(
        dialog?.querySelectorAll<HTMLElement>(
          'button:not([disabled]), a[href], input, select, [tabindex="0"]',
        ) || [],
      );
    controls()[0]?.focus();
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        generation.current++;
        if (job) setJob(null);
        else setSelected(null);
      }
      if (e.key === "Tab") {
        const items = controls();
        const first = items[0],
          last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last?.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first?.focus();
        }
      }
    };
    document.addEventListener("keydown", key);
    return () => {
      document.removeEventListener("keydown", key);
      previous?.focus();
    };
  }, [selected, job?.id]);
  useEffect(() => {
    api<AuthOptions>("/auth/options")
      .then(setAuthOptions)
      .catch(() => setError("Unable to load sign-in options. Try refreshing."));
    api<User>("/api/v1/me")
      .then((value) => {
        setUser(value);
        setAuth("ready");
      })
      .catch((reason) => {
        setAuth("login");
        if (reason.status !== 401) setError(reason.message);
      });
  }, []);
  repositoryFilter.current = JSON.stringify([archived, category]);
  const categoryQuery =
    category === null ? "" : `&category=${encodeURIComponent(category)}`;
  const refresh = async () => {
    const filter = repositoryFilter.current;
    try {
      const [r, j, c] = await Promise.all([
        api<{
          items: Repo[];
          categories?: string[];
          next_cursor?: string | null;
        }>(`/api/v1/repositories?archived=${archived}${categoryQuery}`),
        api<{ items: Run[]; next_cursor?: string | null }>("/api/v1/runs"),
        api<{ stale: boolean; coverage_start: string | null }>(
          "/api/v1/controller",
        ),
      ]);
      if (filter !== repositoryFilter.current) return;
      setCategories(
        r.categories ||
          Array.from(new Set(r.items.map((repo) => repo.category || ""))),
      );
      setRepos((old) => (pages.current.repos ? merge(r.items, old) : r.items));
      if (!pages.current.repos) setRepoCursor(r.next_cursor || null);
      setRuns((old) => (pages.current.runs ? merge(j.items, old) : j.items));
      if (!pages.current.runs) setCursor(j.next_cursor || null);
      setControllerStale(c.stale);
      setCoverage(c.coverage_start);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        setAuth("login");
        setUser(null);
      } else setError((reason as Error).message);
    }
  };
  useEffect(() => {
    if (auth !== "ready" || user?.must_change_password) return;
    void refresh();
    const timer = setInterval(() => void refresh(), 10000);
    return () => clearInterval(timer);
  }, [auth, archived, category, user?.must_change_password]);
  useEffect(() => {
    if (!selected) {
      setDetail(null);
      return;
    }
    let cancelled = false;
    setDetail(null);
    const load = () =>
      api<Repo>("/api/v1/repositories/" + selected)
        .then((value) => {
          if (!cancelled) setDetail(value);
        })
        .catch((e) => !cancelled && setError(e.message));
    void load();
    const timer = setInterval(() => void load(), 5000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [selected]);
  const openRun = async (id: string) => {
    const ticket = ++generation.current;
    try {
      const value = await api<Run>("/api/v1/runs/" + id);
      if (ticket === generation.current) setJob(value);
    } catch (reason) {
      setError((reason as Error).message);
    }
  };
  useEffect(() => {
    if (!job) return;
    const timer = setInterval(() => void openRun(job.id), 5000);
    return () => clearInterval(timer);
  }, [job?.id]);
  const cancelRun = async (run: Run) => {
    if (!user) return;
    if (
      !window.confirm(
        "Cancel this sync? Its Job and pods are deleted. A mirror may be left partly updated until the next sync completes.",
      )
    )
      return;
    setError("");
    try {
      await api(`/api/v1/runs/${run.id}/cancel`, {
        method: "POST",
        headers: { "X-CSRF-Token": user.csrf || "" },
      });
      void openRun(run.id);
      void refresh();
    } catch (reason) {
      setError((reason as Error).message);
    }
  };
  const trigger = async () => {
    if (!detail || !user) return;
    setBusy(true);
    setConflictRun(null);
    setError("");
    try {
      const result = await api<{ id: string }>(
        `/api/v1/repositories/${detail.id}/sync`,
        {
          method: "POST",
          headers: {
            "Idempotency-Key": crypto.randomUUID(),
            "X-CSRF-Token": user.csrf || "",
          },
        },
      );
      void openRun(result.id);
      void refresh();
    } catch (reason) {
      setError((reason as Error).message);
      if (reason instanceof ApiError && reason.runId)
        setConflictRun(reason.runId);
    } finally {
      setBusy(false);
    }
  };
  const logout = async () => {
    try {
      await api("/auth/logout", {
        method: "POST",
        headers: { "X-CSRF-Token": user?.csrf || "" },
      });
      setUser(null);
      setAuth("login");
      setRepos([]);
      setRuns([]);
      setJob(null);
      setSelected(null);
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const loadIdentity = async () => {
    const value = await api<User>("/api/v1/me");
    setUser(value);
    setAuth("ready");
    setError("");
  };
  if (auth === "ready" && (user?.must_change_password || passwordChange))
    return (
      <ChangePassword
        csrf={user?.csrf || ""}
        required={!!user?.must_change_password}
        onChanged={async () => {
          await loadIdentity();
          setPasswordChange(false);
        }}
        onCancel={() => {
          if (user?.must_change_password) void logout();
          else setPasswordChange(false);
        }}
      />
    );
  if (auth !== "ready")
    return (
      <main className="login">
        <section className="login-card" aria-labelledby="login-title">
          <div className="mark">
            <img src={brandLogo} alt="repokiln logo" />
          </div>
          <h1 id="login-title">Welcome to repokiln</h1>
          <p className="login-attribution">
            Made by <span>ChainFire Labs</span>
          </p>
          {error && (
            <p role="alert" className="error">
              {error}
            </p>
          )}
          {auth === "loading" ? (
            <p>Connecting…</p>
          ) : (
            <>
              {authOptions?.localEnabled && (
                <LocalLogin onLogin={loadIdentity} />
              )}
              {authOptions?.localEnabled && authOptions?.oidcEnabled && (
                <div className="login-divider">or</div>
              )}
              {authOptions?.oidcEnabled && (
                <a className="button login-sso" href="/auth/login">
                  Sign in with SSO
                </a>
              )}
              {!authOptions && <p>Loading sign-in options…</p>}
            </>
          )}
        </section>
      </main>
    );
  const active = runs.filter((run) =>
    ["requested", "dispatching", "pending", "running"].includes(run.state),
  );
  const visible = repos.filter(
    (repo) =>
      repo.name.toLowerCase().includes(search.toLowerCase()) &&
      (category === null || (repo.category || "") === category),
  );
  const groups = Array.from(
    new Set(visible.map((repo) => repo.category || "")),
  ).sort((a, b) => (a === "" ? 1 : b === "" ? -1 : a.localeCompare(b)));
  return (
    <div className="app">
      <aside>
        <a className="brand" href="/">
          <img className="brand-logo" src={brandLogo} alt="" />{" "}
          <strong>repokiln</strong>
        </a>
        <p className="eyebrow">WORKSPACE</p>
        <nav>
          <button
            className={view === "repositories" ? "chosen" : ""}
            onClick={() => setView("repositories")}
          >
            ▦ Repositories <span>{repos.length}</span>
          </button>
          <button
            className={view === "jobs" ? "chosen" : ""}
            onClick={() => setView("jobs")}
          >
            ◷ Sync history
          </button>
          <button
            className={view === "storage" ? "chosen" : ""}
            onClick={() => setView("storage")}
          >
            ◫ Storage
          </button>
          <button
            className={view === "incidents" ? "chosen" : ""}
            onClick={() => setView("incidents")}
          >
            ◉ Incidents
          </button>
          {user?.roles.includes("administrator") && (
            <button
              className={view === "replicas" ? "chosen" : ""}
              onClick={() => setView("replicas")}
            >
              ⇄ Replicas
            </button>
          )}
          <button
            className={view === "apikeys" ? "chosen" : ""}
            onClick={() => setView("apikeys")}
          >
            ⚿ API keys
          </button>
          <button
            className={view === "settings" ? "chosen" : ""}
            onClick={() => setView("settings")}
          >
            ⚙ Settings
          </button>
        </nav>
        <div className="aside-bottom">
          <span className={`dot ${controllerStale ? "warn" : ""}`} />
          {controllerStale ? "Observer is stale" : "Observer connected"}
          <small>
            History coverage
            <br />
            {date(coverage)}
          </small>
          <div className="identity">
            {user?.name}
            {user?.auth_method === "local" && (
              <button className="link" onClick={() => setPasswordChange(true)}>
                Change password
              </button>
            )}
            <button onClick={() => void logout()}>Sign out</button>
          </div>
        </div>
      </aside>
      <main>
        <header>
          <div>
            <p className="eyebrow">MIRROR CONTROL PLANE</p>
            <h1>
              {
                {
                  repositories: "Repositories",
                  jobs: "Sync history",
                  storage: "Storage",
                  incidents: "Incidents",
                  settings: "Settings",
                  replicas: "Replicas",
                  apikeys: "API keys",
                }[view]
              }
            </h1>
            <p className="muted">
              {
                {
                  repositories: "A clear view of your package infrastructure.",
                  jobs: "Every observed run, with its attempts and logs.",
                  storage:
                    "Current repository usage and shared filesystem capacity.",
                  incidents: "Failures, recovery and operational alerts.",
                  replicas: "Connected sites and repository distribution.",
                  settings:
                    "Deployment configuration managed by Helm and GitOps.",
                  apikeys: "Personal keys for scripts and CI.",
                }[view]
              }
            </p>
          </div>
          <button
            className="secondary"
            onClick={() => {
              if (view === "settings") {
                setSettingsRefresh((value) => value + 1);
                return;
              }
              pages.current = { repos: false, runs: false };
              void refresh();
            }}
          >
            ↻ Refresh
          </button>
        </header>
        {error && (
          <div role="alert" className="error">
            {error}
            <button aria-label="Dismiss error" onClick={() => setError("")}>
              ×
            </button>
          </div>
        )}
        {controllerStale && (
          <p role="status" className="notice">
            The observer is behind. Status may be out of date and manual syncing
            may be unavailable.
          </p>
        )}
        {view !== "settings" && (
          <section className="stats">
            <div>
              <span>Repositories shown</span>
              <strong>{repos.length}</strong>
              <small>{archived ? "Archived" : "Current"} configuration</small>
            </div>
            <div>
              <span>Active runs shown</span>
              <strong>{active.length.toString().padStart(2, "0")}</strong>
              <small>Pending and in progress</small>
            </div>
            <div>
              <span>Last result</span>
              <strong className="text-stat">
                {runs[0] ? label(runs[0].state) : "No runs yet"}
              </strong>
              <small>{date(runs[0]?.requested_at || null)}</small>
            </div>
          </section>
        )}
        {view === "repositories" ? (
          <>
            <div className="toolbar">
              <h2>
                Package mirrors <span>{visible.length}</span>
              </h2>
              <div>
                <label className="archive">
                  <input
                    type="checkbox"
                    checked={archived}
                    onChange={(e) => {
                      pages.current.repos = false;
                      setRepos([]);
                      setCategory(null);
                      setRepoCursor(null);
                      setArchived(e.target.checked);
                    }}
                  />
                  Archived
                </label>
                <select
                  className="category-filter"
                  aria-label="Repository category"
                  value={category === null ? "all" : `category:${category}`}
                  onChange={(event) => {
                    pages.current.repos = false;
                    setRepos([]);
                    setRepoCursor(null);
                    setCategory(
                      event.target.value === "all"
                        ? null
                        : event.target.value.slice(9),
                    );
                  }}
                >
                  <option value="all">All categories</option>
                  {Array.from(
                    new Set([
                      ...categories,
                      ...(category === null ? [] : [category]),
                    ]),
                  ).map((value) => (
                    <option key={value} value={`category:${value}`}>
                      {value || "Uncategorized"}
                    </option>
                  ))}
                </select>
                <input
                  className="search"
                  aria-label="Search repositories"
                  placeholder="Search repositories…"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                />
              </div>
            </div>
            {groups.map((group) => (
              <section
                className="repository-category"
                key={group}
                aria-label={`${group || "Uncategorized"} repositories`}
              >
                <h3 className="category-title">
                  {group || "Uncategorized"}{" "}
                  <span>
                    {
                      visible.filter((repo) => (repo.category || "") === group)
                        .length
                    }
                  </span>
                </h3>
                <div className="repo-grid">
                  {visible
                    .filter((repo) => (repo.category || "") === group)
                    .map((repo) => {
                      const usage = repo.storage.usage?.data.published;
                      const capacity =
                        repo.storage.capacity?.data.capacity ||
                        repo.storage.usage?.data.capacity;
                      return (
                        <button
                          key={repo.id}
                          className="repo-card"
                          onClick={() => setSelected(repo.id)}
                        >
                          <div className="card-top">
                            <span className="repo-icon">
                              {repo.kind.toUpperCase()}
                            </span>
                            <span>↗</span>
                          </div>
                          <h3>{repo.name}</h3>
                          <p className="repo-url">{repo.config.url}</p>
                          <div className="card-status">
                            {Object.values(repo.storage).some(
                              (s) =>
                                s.data.stale ||
                                s.data.last_observation_status !== "complete",
                            ) && (
                              <span className="danger">
                                Storage stale/unavailable
                              </span>
                            )}
                            <Badge
                              state={
                                repo.observation_stale ||
                                Date.now() -
                                  new Date(repo.observed_at).getTime() >
                                  30000
                                  ? "unknown"
                                  : repo.active_run?.state ||
                                    repo.latest_run?.state ||
                                    "not_synced"
                              }
                            />
                            {repo.conflict && (
                              <span className="danger">Storage conflict</span>
                            )}
                          </div>
                          <dl>
                            <div>
                              <dt>Published files</dt>
                              <dd>{bytes(usage?.allocated_bytes)}</dd>
                            </div>
                            <div>
                              <dt>Shared available</dt>
                              <dd>{bytes(capacity?.available)}</dd>
                            </div>
                            <div>
                              <dt>Last successful sync</dt>
                              <dd>{date(repo.last_success)}</dd>
                            </div>
                            <div>
                              <dt>Storage measured</dt>
                              <dd>
                                {date(
                                  repo.storage.usage?.measured_at ||
                                    repo.storage.capacity?.measured_at ||
                                    null,
                                )}
                              </dd>
                            </div>
                          </dl>
                          <footer>
                            <span>
                              {scheduleText(
                                repo.config,
                                (schedule, timeZone) =>
                                  `${schedule} · ${timeZone}`,
                              )}
                            </span>
                            <span>View mirror →</span>
                          </footer>
                        </button>
                      );
                    })}
                </div>
              </section>
            ))}
            {!visible.length && (
              <div className="empty">
                No repositories to show. Check your filter, access scope, or
                catalog discovery.
              </div>
            )}
            {repoCursor !== null && (
              <button
                className="secondary"
                onClick={() => {
                  const filter = repositoryFilter.current;
                  api<{ items: Repo[]; next_cursor?: string | null }>(
                    `/api/v1/repositories?archived=${archived}${categoryQuery}&cursor=${encodeURIComponent(repoCursor || "")}`,
                  )
                    .then((r) => {
                      if (filter !== repositoryFilter.current) return;
                      pages.current.repos = true;
                      setRepos((old) => merge(old, r.items));
                      setRepoCursor(r.next_cursor || null);
                    })
                    .catch((e) => setError(e.message));
                }}
              >
                Load more repositories
              </button>
            )}
          </>
        ) : view === "storage" ? (
          <StoragePanel />
        ) : view === "replicas" ? (
          <ReplicasPanel csrf={user?.csrf || ""} />
        ) : view === "settings" ? (
          <SettingsPanel refreshSequence={settingsRefresh} />
        ) : view === "apikeys" ? (
          <ApiKeysPanel
            csrf={user?.csrf || ""}
            repos={repos.map((repo) => ({ id: repo.id, name: repo.name }))}
            canOperate={
              !!user?.roles.some((role) =>
                ["operator", "administrator"].includes(role),
              )
            }
            showOwners={!!user?.roles.includes("administrator")}
          />
        ) : view === "incidents" ? (
          <IncidentPanel />
        ) : (
          <>
            <RunTable
              runs={runs}
              repos={repos}
              onOpen={(id) => void openRun(id)}
            />
            {cursor !== null && (
              <button
                className="secondary"
                onClick={() => {
                  api<{ items: Run[]; next_cursor?: string | null }>(
                    `/api/v1/runs?cursor=${encodeURIComponent(cursor || "")}`,
                  )
                    .then((r) => {
                      pages.current.runs = true;
                      setRuns((old) => merge(old, r.items));
                      setCursor(r.next_cursor || null);
                    })
                    .catch((e) => setError(e.message));
                }}
              >
                Load older runs
              </button>
            )}
          </>
        )}
        {(view === "repositories" || view === "storage") && (
          <p className="footnote">
            Capacity is shared filesystem space and must not be summed across
            mirrors. Measurements during a sync are approximate.
          </p>
        )}
      </main>
      {selected && (
        <div
          className="overlay"
          role="presentation"
          onClick={() => setSelected(null)}
        >
          <section
            className="drawer"
            role="dialog"
            aria-modal="true"
            aria-label="Repository details"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              className="close"
              aria-label="Close repository"
              onClick={() => setSelected(null)}
            >
              ×
            </button>
            {detail ? (
              <>
                <p className="eyebrow">
                  {detail.kind.toUpperCase()} REPOSITORY
                </p>
                <h2>{detail.name}</h2>
                <p className="muted">
                  Category: {detail.category || "Uncategorized"}
                </p>
                <a href={detail.config.url} target="_blank" rel="noreferrer">
                  Open package mirror ↗
                </a>
                <p>
                  <Badge state={detail.content_status} />
                </p>
                <p className="muted">
                  HTTP health: {detail.http_health} · Publication consistency:{" "}
                  {detail.publication_consistency}
                </p>
                <dl className="details">
                  <div>
                    <dt>Schedule</dt>
                    <dd>
                      {scheduleText(
                        detail.config,
                        (schedule, timeZone) => `${schedule} (${timeZone})`,
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt>Last success</dt>
                    <dd>{date(detail.last_success)}</dd>
                  </div>
                  <div>
                    <dt>Observed</dt>
                    <dd>{date(detail.observed_at)}</dd>
                  </div>
                </dl>
                {detail.conflict && <p className="error">{detail.conflict}</p>}
                {detail.config.mode !== "hosted" && (
                  <button
                    className="button"
                    disabled={
                      !detail.can_trigger ||
                      !!detail.active_run ||
                      detail.observation_stale ||
                      busy
                    }
                    onClick={() => void trigger()}
                  >
                    {busy
                      ? "Submitting…"
                      : detail.active_run
                        ? "Sync already active"
                        : "Trigger sync ↗"}
                  </button>
                )}
                {error && (
                  <p className="error" role="alert">
                    {error}
                  </p>
                )}
                {conflictRun && (
                  <button
                    className="link"
                    onClick={() => void openRun(conflictRun)}
                  >
                    Open active operation
                  </button>
                )}
                <p className="muted">
                  {!detail.config.manualTriggerEnabled
                    ? "Manual triggering is disabled."
                    : !detail.can_trigger
                      ? "Your permissions or repository policy prevent triggering."
                      : "Overlapping requests are rejected, never queued."}
                </p>
                <p className="notice">
                  Downloads:{" "}
                  {detail.config.access?.enabled
                    ? "credentials required by configuration"
                    : "unrestricted"}
                  . Enforcement must be verified after rollout.
                </p>
                {detail.config.mode === "hosted" && (
                  <HostedPanel
                    id={detail.id}
                    canPublish={detail.can_publish}
                    csrf={user?.csrf || ""}
                    busy={!!detail.active_run}
                    onRun={(id) => void openRun(id)}
                  />
                )}
                {detail.can_manage_credentials && (
                  <CredentialPanel
                    id={detail.id}
                    csrf={user?.csrf || ""}
                    managed={
                      !!detail.config.access?.enabled &&
                      detail.config.access.mode === "managedTokens"
                    }
                    hosted={detail.config.mode === "hosted"}
                    bootstrapManaged={!!detail.config.bootstrap?.enabled}
                  />
                )}
                <p className="muted">
                  Package retention:{" "}
                  {detail.config.retention?.enabled
                    ? `${detail.config.retention.days || 7} day grace period; eligible files are deleted on a later successful operation.`
                    : "grace period disabled"}
                  {typeof detail.storage.usage?.data.retention
                    ?.pending_files === "number" &&
                    ` Pending: ${detail.storage.usage.data.retention.pending_files} files (${bytes(detail.storage.usage.data.retention.pending_apparent_bytes || 0)} apparent).`}
                </p>
                <CurrentStorage
                  usage={detail.storage.usage}
                  capacity={detail.storage.capacity}
                />
                <RevisionPanel
                  id={detail.id}
                  pending={detail.configuration_pending}
                />
                {detail.can_validate && (
                  <button
                    className="secondary"
                    disabled={!!detail.active_run}
                    onClick={() => {
                      api<{ id: string }>(
                        `/api/v1/repositories/${detail.id}/validate`,
                        {
                          method: "POST",
                          headers: {
                            "X-CSRF-Token": user?.csrf || "",
                            "Idempotency-Key": crypto.randomUUID(),
                          },
                        },
                      )
                        .then((value) => void openRun(value.id))
                        .catch((e) => setError(e.message));
                    }}
                  >
                    Validate metadata
                  </button>
                )}
                <RepositoryRuns
                  id={detail.id}
                  onOpen={(id) => void openRun(id)}
                />
              </>
            ) : (
              <p>Loading repository…</p>
            )}
          </section>
        </div>
      )}
      {job && (
        <div
          className="overlay log-overlay"
          role="presentation"
          onClick={() => {
            generation.current++;
            setJob(null);
          }}
        >
          <section
            className="log-dialog"
            role="dialog"
            aria-modal="true"
            aria-label="Sync details"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              className="close"
              aria-label="Close sync"
              onClick={() => {
                generation.current++;
                setJob(null);
              }}
            >
              ×
            </button>
            <p className="eyebrow">SYNC EXECUTION</p>
            <h2>{job.job_name || job.id}</h2>
            <div className="run-summary">
              <Badge state={job.state} />
              <span>{job.origin}</span>
              <span>{date(job.started_at || job.requested_at)}</span>
            </div>
            {job.reason && <p className="notice">{job.reason}</p>}
            {job.cancel_requested_at &&
              ["requested", "dispatching", "pending", "running"].includes(
                job.state,
              ) && (
                <p className="notice" role="status">
                  Cancellation requested {date(job.cancel_requested_at)};
                  waiting for the controller to stop the Job.
                </p>
              )}
            {job.can_cancel && (
              <button className="secondary" onClick={() => void cancelRun(job)}>
                Cancel sync
              </button>
            )}
            {typeof job.progress.stage === "string" && (
              <p>Current stage: {String(job.progress.stage)}</p>
            )}
            {job.last_activity && (
              <p className="muted">
                Last collected activity: {date(job.last_activity)}
              </p>
            )}
            {typeof job.progress.packages_total === "number" && (
              <p>
                Verified packages:{" "}
                {String(job.progress.packages_processed || 0)} /{" "}
                {job.progress.packages_total} ·{" "}
                {bytes(Number(job.progress.bytes_verified || 0))} verified
              </p>
            )}
            {job.publication_status === "promoted" &&
              job.state === "failed" && (
                <p className="notice">
                  The generation was promoted before a later maintenance
                  failure. The failed Job does not imply the previous generation
                  is still active.
                </p>
              )}
            {job.can_restore && (
              <button
                className="secondary"
                onClick={() => {
                  api<{ id: string }>(
                    `/api/v1/repositories/${job.repository_id}/publications/${job.id}/restore`,
                    {
                      method: "POST",
                      headers: {
                        "X-CSRF-Token": user?.csrf || "",
                        "Idempotency-Key": crypto.randomUUID(),
                      },
                    },
                  )
                    .then((value) => void openRun(value.id))
                    .catch((e) => setError(e.message));
                }}
              >
                Restore this retained generation
              </button>
            )}
            {error && (
              <p className="error" role="alert">
                {error}
              </p>
            )}
            <RunEventsPanel id={job.id} />
            <LogViewer key={job.id} run={job} />
          </section>
        </div>
      )}
    </div>
  );
}
function RunTable({
  runs,
  repos,
  onOpen,
}: {
  runs: Run[];
  repos: Repo[];
  onOpen: (id: string) => void;
}) {
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Repository / run</th>
            <th>Outcome</th>
            <th>Origin</th>
            <th>Started</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr key={run.id}>
              <td>
                <strong>
                  {repos.find((r) => r.id === run.repository_id)?.name ||
                    run.repository_id}
                </strong>
                <small>{run.id.slice(0, 8)}</small>
              </td>
              <td>
                <Badge state={run.state} />
              </td>
              <td>{run.origin}</td>
              <td>{date(run.started_at || run.requested_at)}</td>
              <td>
                <button className="link" onClick={() => onOpen(run.id)}>
                  View logs →
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!runs.length && <p className="empty">No observed runs yet.</p>}
    </div>
  );
}
function RepositoryRuns({
  id,
  onOpen,
}: {
  id: string;
  onOpen: (id: string) => void;
}) {
  const [runs, setRuns] = useState<Run[]>([]),
    [error, setError] = useState("");
  useEffect(() => {
    let disposed = false;
    api<{ items: Run[] }>(`/api/v1/repositories/${id}/runs?limit=20`)
      .then((r) => !disposed && setRuns(r.items))
      .catch((e) => !disposed && setError(e.message));
    return () => {
      disposed = true;
    };
  }, [id]);
  return (
    <section>
      <h3>Recent syncs</h3>
      {error && <p role="alert">{error}</p>}
      {runs.map((run) => (
        <button
          className="run-link"
          key={run.id}
          onClick={() => onOpen(run.id)}
        >
          <Badge state={run.state} />
          <span>{date(run.requested_at)}</span>
          <span>→</span>
        </button>
      ))}
      {!runs.length && <p className="muted">No observed runs.</p>}
    </section>
  );
}
const LOG_TAIL = 300;
function LogViewer({ run }: { run: Run }) {
  const [chunks, setChunks] = useState<Chunk[]>([]),
    [attempt, setAttempt] = useState(""),
    [follow, setFollow] = useState(true),
    [status, setStatus] = useState("Connecting");
  const cursor = useRef(0);
  const box = useRef<HTMLPreElement>(null);
  useEffect(() => {
    let fallback: ReturnType<typeof setInterval> | null = null;
    let failures = 0;
    let disposed = false;
    const append = (chunk: Chunk) => {
      if (disposed || chunk.id <= cursor.current) return;
      cursor.current = chunk.id;
      setChunks((old) => [...old, chunk].slice(-LOG_TAIL));
    };
    // tail: start at the bounded window this view keeps, not the full history.
    const source = new EventSource(
      `/api/v1/runs/${run.id}/logs/stream?after=${cursor.current}&tail=${LOG_TAIL}`,
    );
    source.onopen = () => {
      failures = 0;
      setStatus("Connected");
    };
    source.onmessage = (event) => {
      const chunk = JSON.parse(event.data) as Chunk;
      if (chunk.id <= cursor.current) return;
      cursor.current = chunk.id;
      setChunks((old) => [...old, chunk].slice(-LOG_TAIL));
    };
    source.addEventListener("authentication_required", () => {
      setStatus("Session expired — sign in again");
      source.close();
    });
    source.onerror = () => {
      failures++;
      setStatus("Reconnecting…");
      if (failures >= 3 && !fallback) {
        source.close();
        setStatus("Polling fallback");
        fallback = setInterval(() => {
          api<{ items: Chunk[] }>(
            `/api/v1/runs/${run.id}/logs?after=${cursor.current}`,
          )
            .then((value) => value.items.forEach(append))
            .catch((error) => {
              if (error.status === 401 || error.status === 403) {
                setStatus("Session expired — sign in again");
                if (fallback) clearInterval(fallback);
              }
            });
        }, 2000);
      }
    };
    source.addEventListener("unavailable", () =>
      setStatus("Archive unavailable — reconnecting"),
    );
    return () => {
      disposed = true;
      source.close();
      if (fallback) clearInterval(fallback);
    };
  }, [run.id]);
  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [chunks, follow]);
  return (
    <>
      <div className="log-toolbar">
        <label>
          Attempt{" "}
          <select value={attempt} onChange={(e) => setAttempt(e.target.value)}>
            <option value="">All attempts</option>
            {run.attempts?.map((a) => (
              <option key={a.id} value={a.id}>
                {a.pod_name} ({a.state})
              </option>
            ))}
          </select>
        </label>
        <button className="secondary" onClick={() => setFollow(!follow)}>
          {follow ? "Pause follow" : "Follow logs"}
        </button>
        <a href={`/api/v1/runs/${run.id}/logs/download`}>Download ↗</a>
        <span className="muted">{status}</span>
      </div>
      {run.attempts
        ?.filter((a) => !attempt || a.id === attempt)
        .map((a) => (
          <p className="attempt-info" key={a.id}>
            {a.pod_name}: {a.reason || a.state} · Logs: {a.log_status}
            {a.exit_code !== null ? ` · Exit ${a.exit_code}` : ""}
          </p>
        ))}
      <pre className="logs" ref={box} tabIndex={0} aria-label="Sync log output">
        {chunks
          .filter((c) => !attempt || c.attempt_id === attempt)
          .map((c) => c.content)
          .join("") || "Waiting for collected logs…"}
      </pre>
      <small className="muted">
        Showing a bounded tail. Download for the full retained log. Collection
        gaps and expired logs cannot be recovered from this view.
      </small>
    </>
  );
}
createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
    <span className="site-version">repokiln v{appVersion}</span>
    <a
      className="site-credit"
      href="https://chainfirelabs.com"
      target="_blank"
      rel="noopener noreferrer"
    >
      © ChainFire Labs
    </a>
  </React.StrictMode>,
);
