import { useEffect, useState } from "react";
import { api } from "./client";
import type { components } from "./api.generated";

type DeploymentSettings = components["schemas"]["DeploymentSettingsView"];
export function SettingsPanel({
  refreshSequence = 0,
}: {
  refreshSequence?: number;
}) {
  const [settings, setSettings] = useState<DeploymentSettings | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let disposed = false;
    const load = () =>
      api<DeploymentSettings>("/api/v1/settings")
        .then((value) => {
          if (!disposed) {
            setSettings(value);
            setError("");
          }
        })
        .catch((e) => {
          if (!disposed) setError(e.message);
        });
    void load();
    const timer = setInterval(() => void load(), 30000);
    return () => {
      disposed = true;
      clearInterval(timer);
    };
  }, [refreshSequence]);
  const display = (value: string | number | boolean | null) =>
    value === null || value === ""
      ? "Not configured"
      : typeof value === "boolean"
        ? value
          ? "Enabled"
          : "Disabled"
        : String(value);
  return (
    <section className="settings-page">
      <h2>Deployment settings</h2>
      <p className="notice">
        Managed by Helm / GitOps. These settings are read-only. Update the Helm
        values in your deployment configuration to change them.
      </p>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      {!settings && !error && <p>Loading deployment settings…</p>}
      {settings && !settings.deployment_metadata_available && (
        <p className="notice">
          Helm deployment metadata is unavailable. Runtime and observed
          repository settings are shown where available.
        </p>
      )}
      <div className="settings-sections">
        {settings?.sections.map((section) => (
          <details className="settings-category" key={section.id}>
            <summary>
              <span className="settings-category-title">{section.title}</span>
              <span className="settings-summary-meta">
                {section.fields.length}{" "}
                {section.fields.length === 1 ? "setting" : "settings"}
                <span className="settings-chevron" aria-hidden="true" />
              </span>
            </summary>
            <div className="settings-category-content">
              {section.description && (
                <p className="muted">{section.description}</p>
              )}
              <fieldset
                disabled
                className="settings-section"
                aria-label={section.title}
              >
                <div className="settings-fields">
                  {section.fields.map((field) => (
                    <label key={field.key}>
                      <span>{field.label}</span>
                      <input
                        type="text"
                        aria-label={field.label}
                        value={
                          (field.key === "schedule" ||
                            field.key === "timeZone") &&
                          !field.value
                            ? ""
                            : display(field.value)
                        }
                        readOnly
                        title={`${field.key}: ${display(field.value)}`}
                      />
                      <small>{field.key}</small>
                    </label>
                  ))}
                </div>
              </fieldset>
            </div>
          </details>
        ))}
      </div>
    </section>
  );
}
