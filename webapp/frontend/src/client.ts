export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public runId: string | null = null,
  ) {
    super(message);
  }
}
export async function api<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...options,
  });
  if (!response.ok) {
    const body = await response
      .json()
      .catch(() => ({ detail: "Request failed" }));
    const detail = body.detail;
    throw new ApiError(
      response.status,
      typeof detail === "string" ? detail : detail?.reason || "Request failed",
      typeof detail?.runId === "string" ? detail.runId : null,
    );
  }
  return response.status === 204 ? (undefined as T) : response.json();
}
export const date = (value: string | null) =>
  value ? new Date(value).toLocaleString() : "Never";
export const bytes = (value: number | undefined) => {
  if (value === undefined) return "Not measured";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i++;
  }
  return `${value.toFixed(i ? 1 : 0)} ${units[i]}`;
};
