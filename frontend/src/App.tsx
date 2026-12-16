import { useSyncExternalStore } from "react";
import { AccountsList } from "./AccountsList.tsx";
import type { Api } from "./api/client.ts";
import type { TokenStore } from "./api/tokenStore.ts";
import { TokenForm } from "./TokenForm.tsx";

interface Props {
  api: Api;
  store: TokenStore;
}

export function App({ api, store }: Props) {
  const token = useSyncExternalStore(store.subscribe, store.get);
  const notice = useSyncExternalStore(store.subscribe, store.getNotice);

  return (
    <main>
      <h1>Home Budgeter</h1>
      {token === null ? (
        <TokenForm notice={notice} onSubmit={store.set} />
      ) : (
        <>
          <button type="button" onClick={() => { store.clear(); }}>
            Sign out
          </button>
          <h2>Accounts</h2>
          <AccountsList key={token} api={api} />
        </>
      )}
    </main>
  );
}
