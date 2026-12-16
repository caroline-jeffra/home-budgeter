import type { Middleware } from "openapi-fetch";
import type { TokenStore } from "./tokenStore.ts";

export const SIGNED_OUT_NOTICE = "Your token was rejected. Enter a valid token to continue.";

export function createAuthMiddleware(store: TokenStore): Middleware {
  return {
    onRequest({ request }) {
      const token = store.get();
      if (token !== null) request.headers.set("Authorization", `Bearer ${token}`);
    },
    onResponse({ request, response }) {
      if (response.status !== 401) return;
      // A slow request that carried an old token must not sign out a token entered since.
      const current = store.get();
      if (current !== null && request.headers.get("Authorization") === `Bearer ${current}`) {
        store.clear(SIGNED_OUT_NOTICE);
      }
    },
  };
}
