import createClient from "openapi-fetch";
import { createAuthMiddleware } from "./authMiddleware.ts";
import type { paths } from "./schema";
import type { TokenStore } from "./tokenStore.ts";

export interface ApiOptions {
  baseUrl: string;
  store: TokenStore;
  fetch: (request: Request) => Promise<Response>;
}

/** The one typed client. `fetch` is explicit so tests can read the requests it receives. */
export function makeApi({ baseUrl, store, fetch }: ApiOptions) {
  const client = createClient<paths>({ baseUrl, fetch });
  client.use(createAuthMiddleware(store));
  return client;
}

export type Api = ReturnType<typeof makeApi>;
