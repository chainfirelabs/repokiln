import { useEffect, useState } from "react";
import { api, date, bytes } from "./client";

type Repository = {
  id: string;
  name: string;
  source: string;
  kind: string;
  private: boolean;
  enabled: boolean;
  archived?: boolean;
};
type Peer = {
  id: string;
  name: string;
  enabled: boolean;
  revision: number;
  public_url: string;
  last_seen: string | null;
  connected: boolean;
  slots: { source: string; kind: string; protected: boolean }[];
  assignments: string[];
  desired: { source: string; generation: string | null }[];
  reports: Record<
    string,
    {
      state?: string;
      applied?: string;
      run?: string;
      bytes?: number | null;
      files?: number;
      error?: string;
    }
  >;
};
type Status = { role: string; peers: Peer[]; repositories: Repository[] };

export function ReplicasPanel({ csrf }: { csrf: string }) {
  const [status, setStatus] = useState<Status | null>(null),
    [error, setError] = useState("");
  const [name, setName] = useState(""),
    [enrollment, setEnrollment] = useState<{
      id: string;
      token: string;
    } | null>(null);
  const [edits, setEdits] = useState<
    Record<
      string,
      { revision: number; repositories: string[]; enabled: boolean }
    >
  >({});
  const [busy, setBusy] = useState(false);
  const load = async () => {
    try {
      setStatus(await api<Status>("/api/v1/replication"));
      setError("");
    } catch (e) {
      setError((e as Error).message);
    }
  };
  useEffect(() => {
    void load();
    const t = setInterval(() => void load(), 10000);
    return () => clearInterval(t);
  }, []);
  const mutate = async (path: string, body?: unknown, method = "POST") =>
    api<any>(path, {
      method,
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  const action = async (fn: () => Promise<void>) => {
    setBusy(true);
    try {
      await fn();
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <section>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {!status && <p>Loading replicas…</p>}
      {status && status.role !== "primary" && (
        <p className="notice">
          Replica management is available when replication.role is primary. This
          installation is {status.role}.
        </p>
      )}
      {status?.role === "primary" && (
        <>
          <p className="muted">
            Replicas connect outbound to this primary. Check repositories and
            save to assign them. A selection is desired state; progress below
            shows what has arrived.
          </p>
          <form
            className="replica-enroll"
            onSubmit={(e) => {
              e.preventDefault();
              void action(async () => {
                setEnrollment(
                  await mutate("/api/v1/replication/peers", { name }),
                );
                setName("");
              });
            }}
          >
            <label>
              Replica name{" "}
              <input
                value={name}
                required
                maxLength={100}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <button className="button" disabled={busy}>
              Enroll replica
            </button>
          </form>
          {enrollment && (
            <div className="credential-reveal" role="status">
              <strong>Save this credential now; it is shown once.</strong>
              <p>
                Peer ID: <code>{enrollment.id}</code>
              </p>
              <p>
                Secret token: <code>{enrollment.token}</code>
              </p>
              <p>
                Configure replication.peerID and a Secret referenced by
                replication.existingSecret on the replica.
              </p>
              <button className="secondary" onClick={() => setEnrollment(null)}>
                Dismiss
              </button>
            </div>
          )}
          {!status.peers.length && (
            <p className="empty">No replicas enrolled.</p>
          )}
          {status.peers.map((peer) => {
            const edit = edits[peer.id] || {
              revision: peer.revision,
              repositories: peer.assignments,
              enabled: peer.enabled,
            };
            const compatible = (r: Repository) =>
              r.enabled &&
              peer.slots.some(
                (s) =>
                  s.source === r.source &&
                  s.kind === r.kind &&
                  (!r.private || s.protected),
              );
            return (
              <details
                className="replica-panel settings-category"
                key={peer.id}
              >
                <summary>
                  <span className="replica-summary-main">
                    <span className="settings-category-title">{peer.name}</span>
                    <span
                      className={`badge ${!peer.enabled ? "unknown" : peer.connected ? "succeeded" : "stale"}`}
                    >
                      {!peer.enabled
                        ? "Disabled"
                        : peer.connected
                          ? "Connected"
                          : "Offline / awaiting connection"}
                    </span>
                    {edits[peer.id] && (
                      <span className="replica-unsaved">Unsaved changes</span>
                    )}
                  </span>
                  <span className="settings-summary-meta">
                    {peer.assignments.length} assigned
                    <span className="settings-chevron" aria-hidden="true" />
                  </span>
                </summary>
                <div className="settings-category-content">
                  <p className="muted">Last seen: {date(peer.last_seen)}</p>
                  <p className="muted">
                    Peer {peer.id}. Private repositories require a protected
                    compatible destination. Unchecking stops future updates;
                    retained files are not deleted.
                  </p>
                  <label>
                    <input
                      type="checkbox"
                      checked={edit.enabled}
                      onChange={(e) =>
                        setEdits({
                          ...edits,
                          [peer.id]: { ...edit, enabled: e.target.checked },
                        })
                      }
                    />{" "}
                    Enabled
                  </label>
                  <div className="replica-assignments">
                    {status.repositories.map((repo) => {
                      const report = peer.reports[repo.source];
                      const desired = peer.desired.find(
                        (d) => d.source === repo.source,
                      );
                      return (
                        <div className="replica-assignment" key={repo.id}>
                          <label>
                            <input
                              type="checkbox"
                              checked={edit.repositories.includes(repo.id)}
                              disabled={
                                busy ||
                                (!compatible(repo) &&
                                  !edit.repositories.includes(repo.id))
                              }
                              onChange={(e) =>
                                setEdits({
                                  ...edits,
                                  [peer.id]: {
                                    ...edit,
                                    repositories: e.target.checked
                                      ? [...edit.repositories, repo.id]
                                      : edit.repositories.filter(
                                          (id) => id !== repo.id,
                                        ),
                                  },
                                })
                              }
                            />
                            <strong>{repo.name}</strong>{" "}
                            <span className="muted">
                              {repo.kind.toUpperCase()}
                              {repo.private ? " · Private" : ""}
                            </span>
                          </label>
                          <small className="muted">
                            {!repo.enabled
                              ? repo.archived
                                ? "Archived — uncheck to remove assignment"
                                : "Export disabled in Helm"
                              : !compatible(repo)
                                ? "Waiting for compatible destination"
                                : !peer.assignments.includes(repo.id)
                                  ? "Not assigned"
                                  : !desired?.generation
                                    ? "Waiting for primary snapshot"
                                    : report?.applied === desired.generation
                                      ? "Current"
                                      : report?.state || "Pending delivery"}
                          </small>
                          <small className="muted">
                            Desired generation: {desired?.generation || "None"}{" "}
                            · Applied: {report?.applied || "None"}
                          </small>
                          {report?.run && peer.public_url && (
                            <a
                              href={`${peer.public_url}/?run=${encodeURIComponent(report.run)}`}
                              target="_blank"
                              rel="noopener noreferrer"
                            >
                              View job and logs on replica ↗
                            </a>
                          )}
                          {typeof report?.bytes === "number" && (
                            <small>
                              {bytes(report.bytes)} · {report.files ?? "—"}{" "}
                              files
                            </small>
                          )}
                          {report?.error && (
                            <p className="error">{report.error}</p>
                          )}
                        </div>
                      );
                    })}
                  </div>
                  <div className="panel-actions">
                    <button
                      className="button"
                      disabled={busy || !edits[peer.id]}
                      onClick={() => {
                        if (
                          peer.assignments.some(
                            (id) => !edit.repositories.includes(id),
                          ) &&
                          !window.confirm(
                            "Stop updates for unchecked repositories? Existing replica files will be retained.",
                          )
                        )
                          return;
                        void action(async () => {
                          await mutate(
                            `/api/v1/replication/peers/${peer.id}`,
                            edit,
                            "PUT",
                          );
                          setEdits((previous) => {
                            const next = { ...previous };
                            delete next[peer.id];
                            return next;
                          });
                        });
                      }}
                    >
                      Save assignments
                    </button>
                    <button
                      className="secondary"
                      disabled={busy || !peer.enabled}
                      onClick={() =>
                        void action(async () => {
                          await mutate(
                            `/api/v1/replication/peers/${peer.id}/sync`,
                          );
                        })
                      }
                    >
                      Sync now
                    </button>
                    <button
                      className="secondary"
                      disabled={busy}
                      onClick={() => {
                        if (
                          !window.confirm(
                            "Rotate this replica credential? Update its Secret before it can reconnect.",
                          )
                        )
                          return;
                        void action(async () => {
                          const next = await mutate(
                            `/api/v1/replication/peers/${peer.id}/rotate`,
                          );
                          setEnrollment({ id: peer.id, token: next.token });
                        });
                      }}
                    >
                      Rotate token
                    </button>
                    <button
                      className="secondary"
                      disabled={busy || !edits[peer.id]}
                      onClick={() => {
                        setEdits((previous) => {
                          const next = { ...previous };
                          delete next[peer.id];
                          return next;
                        });
                        void load();
                      }}
                    >
                      Discard / refresh
                    </button>
                  </div>
                </div>
              </details>
            );
          })}
        </>
      )}
    </section>
  );
}
