import React, { useEffect, useState } from "react";
import { api, date, bytes } from "./client";

type Artifact = {
  id: string;
  name: string;
  version: string;
  architecture: string;
  size: number;
  state: string;
  sha256: string;
};
type Credential = {
  id: string;
  name: string;
  purpose: string;
  repositories: string[];
  expires_at: string;
  revoked_at: string | null;
  managed_by?: string;
};
const headers = (csrf: string) => ({
  "X-CSRF-Token": csrf,
  "Idempotency-Key": crypto.randomUUID(),
});

export function HostedPanel({
  id,
  csrf,
  canPublish,
  busy,
  onRun,
}: {
  id: string;
  csrf: string;
  canPublish: boolean;
  busy: boolean;
  onRun: (id: string) => void;
}) {
  const [items, setItems] = useState<Artifact[]>([]),
    [error, setError] = useState(""),
    [working, setWorking] = useState(false),
    [nextCursor, setNextCursor] = useState<string | null>(null);
  const reload = () =>
    api<{ items: Artifact[]; next_cursor: string | null }>(
      `/api/v1/repositories/${id}/packages`,
    )
      .then((data) => {
        setItems(data.items);
        setNextCursor(data.next_cursor);
      })
      .catch((e) => setError(e.message));
  useEffect(() => {
    void reload();
  }, [id]);
  const upload = async (file: File) => {
    setWorking(true);
    setError("");
    try {
      await api(`/api/v1/repositories/${id}/uploads`, {
        method: "POST",
        headers: {
          ...headers(csrf),
          "Content-Type": "application/octet-stream",
        },
        body: file,
      });
      await reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setWorking(false);
    }
  };
  const publish = async () => {
    setWorking(true);
    setError("");
    try {
      const run = await api<{ id: string }>(
        `/api/v1/repositories/${id}/publish`,
        { method: "POST", headers: headers(csrf) },
      );
      onRun(run.id);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setWorking(false);
    }
  };
  const retire = async (artifact: string) => {
    try {
      await api(`/api/v1/repositories/${id}/packages/${artifact}/retire`, {
        method: "POST",
        headers: headers(csrf),
      });
      await reload();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <section className="management-panel">
      <h3>Custom packages</h3>
      <p className="muted">
        Uploads are staged. Publish a signed generation to make staged packages
        available.
      </p>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      {canPublish && (
        <div className="panel-actions">
          <label className="upload-label">
            Upload package
            <input
              aria-label="Upload package"
              type="file"
              accept=".deb,.rpm"
              disabled={working}
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void upload(file);
                e.target.value = "";
              }}
            />
          </label>
          <button
            className="button"
            disabled={working || busy}
            onClick={() => void publish()}
          >
            {working
              ? "Working…"
              : busy
                ? "Operation already active"
                : "Publish generation"}
          </button>
        </div>
      )}
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Package</th>
              <th>Version / architecture</th>
              <th>State</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.id}>
                <td>
                  {item.name}
                  <small>{bytes(item.size)}</small>
                </td>
                <td>
                  {item.version}
                  <small>{item.architecture}</small>
                </td>
                <td>{item.state.replaceAll("_", " ")}</td>
                <td>
                  {canPublish &&
                    !busy &&
                    !["retired", "retire_requested"].includes(item.state) && (
                      <button
                        className="link"
                        onClick={() => void retire(item.id)}
                      >
                        Retire
                      </button>
                    )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {nextCursor && (
        <button
          className="button"
          onClick={() => {
            void api<{ items: Artifact[]; next_cursor: string | null }>(
              `/api/v1/repositories/${id}/packages?cursor=${encodeURIComponent(nextCursor)}`,
            )
              .then((data) => {
                setItems((previous) => [...previous, ...data.items]);
                setNextCursor(data.next_cursor);
              })
              .catch((e) => setError(e.message));
          }}
        >
          Load more packages
        </button>
      )}
      {!items.length && <p className="muted">No uploaded packages.</p>}
    </section>
  );
}

export function CredentialPanel({
  id,
  csrf,
  managed,
  hosted,
  bootstrapManaged = false,
}: {
  id: string;
  csrf: string;
  managed: boolean;
  hosted: boolean;
  bootstrapManaged?: boolean;
}) {
  const [items, setItems] = useState<Credential[]>([]),
    [name, setName] = useState(""),
    [purpose, setPurpose] = useState(managed ? "download" : "publish"),
    [days, setDays] = useState(30),
    [secret, setSecret] = useState(""),
    [error, setError] = useState("");
  const load = () =>
    api<{ items: Credential[] }>("/api/v1/download-credentials")
      .then((value) =>
        setItems(value.items.filter((item) => item.repositories.includes(id))),
      )
      .catch((e) => setError(e.message));
  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), 10000);
    return () => clearInterval(timer);
  }, [id]);
  const create = async (e: React.FormEvent) => {
    e.preventDefault();
    setSecret("");
    setError("");
    try {
      const value = await api<{
        username: string;
        secret: string;
        bearerToken?: string;
      }>("/api/v1/download-credentials", {
        method: "POST",
        headers: { ...headers(csrf), "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          purpose,
          repositories: [id],
          expires_in_days: days,
        }),
      });
      setSecret(
        value.bearerToken ||
          `login ${value.username}\npassword ${value.secret}`,
      );
      setName("");
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const revoke = async (key: string) => {
    try {
      await api(`/api/v1/download-credentials/${key}/revoke`, {
        method: "POST",
        headers: headers(csrf),
      });
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <section className="management-panel">
      <h3>Repository credentials</h3>
      {bootstrapManaged && (
        <p className="notice">
          Credentials are managed by Helm. Update bootstrap values and their
          Kubernetes Secrets, then redeploy to change them.
        </p>
      )}
      {!managed && (
        <p className="muted">
          Download access is{" "}
          {hosted ? "configured separately" : "public or Secret-backed"}.
          Managed read credentials are disabled.
        </p>
      )}
      {(managed || hosted) && (
        <form className="credential-form" onSubmit={(e) => void create(e)}>
          <fieldset className="credential-fields" disabled={bootstrapManaged}>
            <label>
              Name
              <input
                value={name}
                required
                maxLength={100}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label>
              Purpose
              <select
                value={purpose}
                onChange={(e) => setPurpose(e.target.value)}
              >
                {managed && <option value="download">Read packages</option>}
                {hosted && <option value="publish">CI publishing</option>}
              </select>
            </label>
            <label>
              Expires in days
              <input
                type="number"
                value={days}
                min={1}
                max={365}
                onChange={(e) => setDays(Number(e.target.value))}
              />
            </label>
            <button className="secondary" type="submit">
              Create credential
            </button>
          </fieldset>
        </form>
      )}
      {secret && (
        <div className="credential-reveal">
          <p>Copy this credential now. It will not be shown again.</p>
          <pre>{secret}</pre>
          <button
            className="secondary"
            onClick={() => void navigator.clipboard.writeText(secret)}
          >
            Copy
          </button>
          <button className="secondary" onClick={() => setSecret("")}>
            Dismiss secret
          </button>
        </div>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {items.map((item) => (
        <div className="run-link" key={item.id}>
          <span>
            {item.name}
            <small>
              {" "}
              · {item.purpose} · expires {date(item.expires_at)}
              {item.managed_by === "helm" && " · Managed by Helm"}
            </small>
          </span>
          {item.revoked_at ? (
            <span>Revoked</span>
          ) : (
            <button
              className="link"
              disabled={item.managed_by === "helm"}
              title={item.managed_by === "helm" ? "Managed by Helm" : undefined}
              onClick={() => void revoke(item.id)}
            >
              Revoke
            </button>
          )}
        </div>
      ))}
    </section>
  );
}

type Revision = {
  id: string;
  config_hash: string;
  observed_at: string;
  config: Record<string, unknown>;
};
export function RevisionPanel({
  id,
  pending,
}: {
  id: string;
  pending: boolean;
}) {
  const [items, setItems] = useState<Revision[]>([]),
    [selected, setSelected] = useState<Revision | null>(null),
    [error, setError] = useState("");
  useEffect(() => {
    api<{ items: Revision[] }>(`/api/v1/repositories/${id}/revisions`)
      .then((value) => setItems(value.items))
      .catch((e) => setError(e.message));
  }, [id]);
  return (
    <section>
      <h3>Configuration revisions</h3>
      <p className="muted">
        {pending
          ? "Current configuration has not completed a successful operation."
          : "Current configuration has a successful operation."}
      </p>
      {error && <p role="alert">{error}</p>}
      {items.map((item) => (
        <button
          key={item.id}
          className="run-link"
          onClick={() => setSelected(selected?.id === item.id ? null : item)}
        >
          <code>{item.config_hash.slice(0, 12)}</code>
          <span>{date(item.observed_at)}</span>
        </button>
      ))}
      {selected && (
        <pre className="configuration-json">
          {JSON.stringify(selected.config, null, 2)}
        </pre>
      )}
    </section>
  );
}

type StorageSample = {
  measured_at: string;
  data: {
    status: string;
    published?: {
      allocated_bytes: number;
      apparent_bytes?: number;
      files?: number;
    };
    attributable_allocated_bytes?: number;
    stale?: boolean;
    last_observation_status?: string;
    changed_during_scan?: boolean;
    capacity?: { available: number; total: number; used: number };
  };
};
function storageStatus(sample?: StorageSample | null) {
  if (!sample || sample.data.status !== "complete") return "Not measured";
  if (
    sample.data.last_observation_status &&
    sample.data.last_observation_status !== "complete"
  )
    return "Latest scan unavailable; showing last successful scan";
  if (sample.data.stale) return "Stale sample";
  if (sample.data.changed_during_scan)
    return "Approximate: files changed during scan";
  return "Measured";
}

export function CurrentStorage({
  usage,
  capacity,
}: {
  usage?: StorageSample;
  capacity?: StorageSample;
}) {
  const data = usage?.data.status === "complete" ? usage.data : undefined;
  const filesystem = capacity?.data.capacity || usage?.data.capacity;
  return (
    <section aria-label="Current storage usage">
      <h3>Current storage</h3>
      <dl className="details">
        <div>
          <dt>Total on disk</dt>
          <dd>
            {bytes(
              data?.attributable_allocated_bytes ??
                data?.published?.allocated_bytes,
            )}
          </dd>
        </div>
        <div>
          <dt>Published on disk</dt>
          <dd>{bytes(data?.published?.allocated_bytes)}</dd>
        </div>
        <div>
          <dt>Files</dt>
          <dd>{data?.published?.files?.toLocaleString() ?? "—"}</dd>
        </div>
        <div>
          <dt>Usage measured</dt>
          <dd>{date(usage?.measured_at || null)}</dd>
        </div>
        <div>
          <dt>Status</dt>
          <dd>{storageStatus(usage)}</dd>
        </div>
        <div>
          <dt>Shared filesystem capacity</dt>
          <dd>{bytes(filesystem?.total)}</dd>
        </div>
        <div>
          <dt>Shared available space</dt>
          <dd>{bytes(filesystem?.available)}</dd>
        </div>
      </dl>
    </section>
  );
}
export function StoragePanel() {
  type Target = {
    id: string;
    type: string;
    repositories: { id: string; name: string; usage: StorageSample | null }[];
    capacity: StorageSample | null;
    independent_capacity_verified: boolean;
  };
  const [targets, setTargets] = useState<Target[]>([]),
    [error, setError] = useState("");
  const reload = () =>
    api<{ items: Target[] }>("/api/v1/storage-targets")
      .then((value) => {
        setTargets(value.items);
        setError("");
      })
      .catch((e) => setError(e.message));
  useEffect(() => {
    void reload();
    const timer = setInterval(() => void reload(), 30000);
    return () => clearInterval(timer);
  }, []);
  return (
    <section>
      <div className="toolbar">
        <h2>Storage usage</h2>
        <button className="secondary" onClick={() => void reload()}>
          Refresh storage
        </button>
      </div>
      <p className="muted">
        Repository usage counts the files within each repository. Filesystem
        capacity is shared and shown once per configured export or claim.
      </p>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <div className="storage-targets">
        {targets.map((target) => {
          const capacity = target.capacity?.data.capacity;
          return (
            <article className="repo-card storage-target" key={target.id}>
              <h3>{target.type.toUpperCase()} storage</h3>
              <dl>
                <div>
                  <dt>Total client-visible</dt>
                  <dd>{bytes(capacity?.total)}</dd>
                </div>
                <div>
                  <dt>Filesystem used</dt>
                  <dd>{bytes(capacity?.used)}</dd>
                </div>
                <div>
                  <dt>Available</dt>
                  <dd>{bytes(capacity?.available)}</dd>
                </div>
                <div>
                  <dt>Capacity measured</dt>
                  <dd>{date(target.capacity?.measured_at || null)}</dd>
                </div>
              </dl>
              {capacity && (
                <meter
                  aria-label="Filesystem capacity used"
                  min={0}
                  max={capacity.total}
                  value={capacity.used}
                />
              )}
              <div className="table-wrap">
                <table>
                  <caption>Per-repository file usage</caption>
                  <thead>
                    <tr>
                      <th>Repository</th>
                      <th>Total on disk</th>
                      <th>Published on disk</th>
                      <th>Files</th>
                      <th>Measured</th>
                      <th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {target.repositories.map((repo) => {
                      const sample = repo.usage;
                      const usage =
                        sample?.data.status === "complete"
                          ? sample.data
                          : undefined;
                      return (
                        <tr key={repo.id}>
                          <th scope="row">{repo.name}</th>
                          <td>
                            {bytes(
                              usage?.attributable_allocated_bytes ??
                                usage?.published?.allocated_bytes,
                            )}
                          </td>
                          <td>{bytes(usage?.published?.allocated_bytes)}</td>
                          <td>
                            {usage?.published?.files?.toLocaleString() ?? "—"}
                          </td>
                          <td>{date(sample?.measured_at || null)}</td>
                          <td>{storageStatus(sample)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
              <p className="muted">
                Total on disk includes published files, staging, log spool and
                retained generations, with hard links counted once within the
                repository. Allocation is reported by the mounted filesystem;
                other exports or claims may share the same underlying storage.
              </p>
            </article>
          );
        })}
      </div>
      {!targets.length && !error && (
        <p className="muted">No storage measurements available yet.</p>
      )}
    </section>
  );
}

export function IncidentPanel() {
  type Incident = {
    id: string;
    repository_id: string;
    category: string;
    state: string;
    detail: string;
    opened_at: string;
    resolved_at: string | null;
  };
  const [items, setItems] = useState<Incident[]>([]),
    [error, setError] = useState("");
  useEffect(() => {
    const load = () =>
      api<{ items: Incident[] }>("/api/v1/incidents")
        .then((value) => setItems(value.items))
        .catch((e) => setError(e.message));
    void load();
    const timer = setInterval(() => void load(), 10000);
    return () => clearInterval(timer);
  }, []);
  return (
    <section>
      <h2>Operational incidents</h2>
      <p className="muted">
        Repeated failures stay in one incident until recovery. Alerts do not
        cancel running operations.
      </p>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      {items.map((item) => (
        <article className="stats" key={item.id}>
          <div>
            <h3>{item.category.replaceAll("_", " ")}</h3>
            <p>{item.detail}</p>
            <small>
              {item.state} · opened {date(item.opened_at)}
              {item.resolved_at ? " · resolved " + date(item.resolved_at) : ""}
            </small>
          </div>
        </article>
      ))}
      {!items.length && <p className="muted">No observed incidents.</p>}
    </section>
  );
}

export function RunEventsPanel({ id }: { id: string }) {
  type Event = {
    id: number;
    state: string;
    detail: string | null;
    created_at: string;
  };
  const [items, setItems] = useState<Event[]>([]),
    [error, setError] = useState("");
  useEffect(() => {
    let disposed = false;
    const load = () =>
      api<{ items: Event[] }>(`/api/v1/runs/${id}/events`)
        .then((value) => {
          if (!disposed) setItems(value.items);
        })
        .catch((e) => !disposed && setError(e.message));
    void load();
    const timer = setInterval(() => void load(), 5000);
    return () => {
      disposed = true;
      clearInterval(timer);
    };
  }, [id]);
  return (
    <details className="event-timeline">
      <summary>Operation timeline</summary>
      {error && <p role="alert">{error}</p>}
      {items.map((item) => (
        <p key={item.id}>
          <time>{date(item.created_at)}</time> · {item.state}
          <small>{item.detail ? " · " + item.detail.slice(0, 1000) : ""}</small>
        </p>
      ))}
    </details>
  );
}
