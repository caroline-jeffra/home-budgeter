import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App.tsx";
import { makeApi } from "./api/client.ts";
import { browserStorage, createTokenStore } from "./api/tokenStore.ts";
import "./index.css";

const root = document.getElementById("root");
if (root === null) {
  throw new Error("index.html has no #root element");
}

const store = createTokenStore(browserStorage);
const api = makeApi({
  baseUrl: window.location.origin,
  store,
  fetch: (request) => window.fetch(request),
});

createRoot(root).render(
  <StrictMode>
    <App api={api} store={store} />
  </StrictMode>,
);
