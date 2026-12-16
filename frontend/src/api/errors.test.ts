import { describeError, isErrorEnvelope } from "./errors.ts";

describe("isErrorEnvelope", () => {
  test("accepts the API's error envelope", () => {
    expect(isErrorEnvelope({ error: { code: "not_found", message: "No such thing", details: null } })).toBe(true);
  });

  test.each([null, "text", 42, {}, { error: "x" }, { error: { code: "x" } }, { error: { message: 3 } }])(
    "rejects %j",
    (value) => {
      expect(isErrorEnvelope(value)).toBe(false);
    },
  );
});

describe("describeError", () => {
  test("uses the envelope's message", () => {
    const body = { error: { code: "internal", message: "Something broke", details: null } };
    expect(describeError(body, new Response(null, { status: 500 }))).toBe("Something broke");
  });

  test("falls back to the status text for a non-JSON body", () => {
    const response = new Response("<html>", { status: 502, statusText: "Bad Gateway" });
    expect(describeError("<html>", response)).toBe("502 Bad Gateway");
  });

  test("falls back to the bare status without status text", () => {
    expect(describeError(undefined, new Response(null, { status: 503 }))).toBe("HTTP 503");
  });
});
