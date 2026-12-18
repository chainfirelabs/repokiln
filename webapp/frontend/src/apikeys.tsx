import React, { useEffect, useState } from "react";
import { api, date } from "./client";
import type { components } from "./api.generated";

type ApiKey = components["schemas"]["ApiKeyView"];
type Created = components["schemas"]["ApiKeyCreated"];
type RepoChoice = { id: string; name: string };

const EXPIRY = [
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
  { value: "180", label: "180 days" },
  { value: "365", label: "1 year" },
  { value: "never", label: "Never expires" },
];

export function ApiKeysPanel({
  csrf,
  repos,
  canOperate,
  showOwners,
}: {
  csrf: string;
  repos: RepoChoice[];
  canOperate: boolean;
  showOwners: boolean;
}) {
  const [items, setItems] = useState<ApiKey[]>([]),
    [name, setName] = useState(""),
    [role, setRole] = useState(canOperate ? "operator" : "viewer"),
    [everything, setEverything] = useState(true),
    [chosen, setChosen] = useState<string[]>([]),
    [expiry, setExpiry] = useState("90"),
    [created, setCreated] = useState<Created | null>(null),
    [error, setError] = useState("");
  const names = Object.fromEntries(repos.map((repo) => [repo.id, repo.name]));
  const load = () =>
    api<{ items: ApiKey[] }>("/api/v1/api-keys")
      .then((value) => setItems(value.items))
      .catch((e) => setError(e.message));
  useEffect(() => {
    void load();
  }, []);
  const create = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreated(null);
    setError("");
    if (!everything && chosen.length === 0) {
      setError("Choose at least one repository, or all repositories.");
      return;
    }
    try {
      const value = await api<Created>("/api/v1/api-keys", {
        method: "POST",
        headers: { "X-CSRF-Token": csrf, "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          role,
          repositories: everything ? ["*"] : chosen,
          expires_in_days: expiry === "never" ? null : Number(expiry),
        }),
      });
      setCreated(value);
      setName("");
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const revoke = async (key: ApiKey) => {
    if (
      !window.confirm(
        `Revoke the API key "${key.name}"? Scripts using it stop working.`,
      )
    )
      return;
    try {
      await api(`/api/v1/api-keys/${key.id}/revoke`, {
        method: "POST",
        headers: { "X-CSRF-Token": csrf },
      });
      await load();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const scope = (key: ApiKey) =>
    key.repositories.includes("*")
      ? "all repositories"
      : key.repositories.map((id) => names[id] || id).join(", ");
  const example = created
    ? `curl -X POST \\\n  -H "Authorization: Bearer ${created.token}" \\\n  -H "Idempotency-Key: $(uuidgen)" \\\n  ${window.location.origin}/api/v1/repositories/<repository-id>/sync`
    : "";
  return (
    <section className="settings-page api-keys">
      <h2>API keys</h2>
      <p className="muted">
        A key lets scripts and CI call the API as you, without signing in. Send
        it as <code>Authorization: Bearer &lt;key&gt;</code>. Keys can read
        (viewer) or also start and cancel syncs (operator), never more than you
        can. Keys cannot manage keys.
      </p>
      <form className="credential-form" onSubmit={(e) => void create(e)}>
        <fieldset className="credential-fields">
          <label>
            Name
            <input
              value={name}
              required
              maxLength={100}
              placeholder="nightly-sync"
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label>
            Access
            <select value={role} onChange={(e) => setRole(e.target.value)}>
              <option value="viewer">
                Viewer: read repositories, runs and logs
              </option>
              {canOperate && (
                <option value="operator">
                  Operator: also start and cancel syncs
                </option>
              )}
            </select>
          </label>
          <label>
            Expires
            <select value={expiry} onChange={(e) => setExpiry(e.target.value)}>
              {EXPIRY.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          {expiry === "never" && (
            <p className="notice">
              This key works until it is revoked. Store it like a password.
            </p>
          )}
          <label className="checkbox">
            <input
              type="checkbox"
              checked={everything}
              onChange={(e) => setEverything(e.target.checked)}
            />
            All repositories, including ones added later
          </label>
          {!everything && (
            <div
              className="repository-choices"
              role="group"
              aria-label="Repositories"
            >
              {repos.map((repo) => (
                <label className="checkbox" key={repo.id}>
                  <input
                    type="checkbox"
                    checked={chosen.includes(repo.id)}
                    onChange={(e) =>
                      setChosen((value) =>
                        e.target.checked
                          ? [...value, repo.id]
                          : value.filter((id) => id !== repo.id),
                      )
                    }
                  />
                  {repo.name}
                </label>
              ))}
            </div>
          )}
          <button className="secondary" type="submit">
            Create API key
          </button>
        </fieldset>
      </form>
      {created && (
        <div className="credential-reveal" role="status">
          <p>
            <strong>Copy this key now. It will not be shown again.</strong>
          </p>
          <pre>{created.token}</pre>
          <button
            className="secondary"
            onClick={() => void navigator.clipboard.writeText(created.token)}
          >
            Copy key
          </button>
          <button className="secondary" onClick={() => setCreated(null)}>
            Dismiss
          </button>
          <p className="muted">Example: start a sync</p>
          <pre>{example}</pre>
        </div>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {items.length === 0 && <p className="muted">No API keys yet.</p>}
      {items.map((key) => (
        <div className="run-link" key={key.id}>
          <span>
            {key.name}
            <small>
              {" "}
              · {key.role} · {scope(key)}
              {showOwners && ` · ${key.owner_name}`}
              <br />
              Created {date(key.created_at)} · Expires{" "}
              {key.expires_at ? date(key.expires_at) : "never"} · Last used{" "}
              {date(key.last_used_at)}
            </small>
          </span>
          {key.revoked_at ? (
            <span>Revoked</span>
          ) : key.expires_at && new Date(key.expires_at) <= new Date() ? (
            <span>Expired</span>
          ) : (
            <button className="link" onClick={() => void revoke(key)}>
              Revoke
            </button>
          )}
        </div>
      ))}
    </section>
  );
}
