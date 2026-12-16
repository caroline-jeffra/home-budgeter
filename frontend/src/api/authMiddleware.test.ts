import { createAuthMiddleware } from "./authMiddleware.ts";
import { createTokenStore } from "./tokenStore.ts";
import { makeApi } from "./client.ts";

function setup(respond: (request: Request) => Response | Promise<Response>) {
  const store = createTokenStore(localStorage);
  const requests: Request[] = [];
  const fetch = vi.fn(async (request: Request) => {
    requests.push(request);
    return respond(request);
  });
  const api = makeApi({ baseUrl: "http://localhost", store, fetch });
  return { store, requests, api, fetch };
}

const ok = () => Response.json([]);
const unauthorized = () =>
  Response.json(
    { error: { code: "unauthorized", message: "Missing or wrong token", details: null } },
    { status: 401 },
  );

describe("the auth middleware", () => {
  test("sends the bearer token", async () => {
    const { store, api, requests } = setup(ok);
    store.set("secret");
    await api.GET("/v1/accounts");
    expect(requests[0]?.headers.get("Authorization")).toBe("Bearer secret");
  });

  test("sends no header without a token", async () => {
    const { api, requests } = setup(ok);
    await api.GET("/v1/accounts");
    expect(requests[0]?.headers.has("Authorization")).toBe(false);
  });

  test("a 401 clears the token, sets a notice and notifies", async () => {
    const { store, api } = setup(unauthorized);
    store.set("secret");
    const listener = vi.fn();
    store.subscribe(listener);
    await api.GET("/v1/accounts");
    expect(store.get()).toBeNull();
    expect(store.getNotice()).not.toBeNull();
    expect(listener).toHaveBeenCalled();
  });

  test("a 401 for a stale token does not clear a newly entered one", async () => {
    let release: (() => void) | undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { store, api } = setup(async () => {
      await gate;
      return unauthorized();
    });
    store.set("old");
    const pending = api.GET("/v1/accounts");
    store.set("new");
    release?.();
    await pending;
    expect(store.get()).toBe("new");
  });

  test("other errors leave the token alone", async () => {
    const { store, api } = setup(() => new Response("nope", { status: 502 }));
    store.set("secret");
    await api.GET("/v1/accounts");
    expect(store.get()).toBe("secret");
  });

  test("createAuthMiddleware is a plain middleware object", () => {
    const middleware = createAuthMiddleware(createTokenStore(localStorage));
    expect(typeof middleware.onRequest).toBe("function");
    expect(typeof middleware.onResponse).toBe("function");
  });
});
