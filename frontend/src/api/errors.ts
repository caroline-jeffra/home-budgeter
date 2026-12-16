import type { components } from "./schema";

export type ErrorEnvelope = components["schemas"]["ErrorResponse"];

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

export function isErrorEnvelope(value: unknown): value is ErrorEnvelope {
  if (!isRecord(value) || !isRecord(value["error"])) return false;
  return typeof value["error"]["code"] === "string" && typeof value["error"]["message"] === "string";
}

/** The envelope's message, or the status for a body that isn't one, such as a proxy's 502. */
export function describeError(error: unknown, response: Response): string {
  if (isErrorEnvelope(error)) return error.error.message;
  return response.statusText ? `${response.status} ${response.statusText}` : `HTTP ${response.status}`;
}
