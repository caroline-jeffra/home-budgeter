export const TOKEN_KEY = "home-budgeter.token";

export type TokenStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

/**
 * `window.localStorage` read on every call, not once: reading the property itself throws a
 * `SecurityError` when storage is blocked, and here that happens inside the store's guards.
 */
export const browserStorage: TokenStorage = {
  getItem: (key) => window.localStorage.getItem(key),
  setItem: (key, value) => {
    window.localStorage.setItem(key, value);
  },
  removeItem: (key) => {
    window.localStorage.removeItem(key);
  },
};

export interface TokenStore {
  get(): string | null;
  set(token: string): void;
  /** Removes the token. A notice explains why, for the form to show; `set` drops it. */
  clear(notice?: string): void;
  getNotice(): string | null;
  /** `useSyncExternalStore`-compatible: returns the unsubscribe function. */
  subscribe(listener: () => void): () => void;
}

/**
 * The one place that reads, writes and clears the token. The token in memory is the truth:
 * it is read from storage once, at creation, and every later write to storage is best effort.
 * Any storage call can throw (blocked or private storage, a full quota), so each is guarded;
 * a failed write keeps the session working until the tab closes, and a failed delete still
 * signs the session out.
 */
export function createTokenStore(storage: TokenStorage): TokenStore {
  const listeners = new Set<() => void>();
  let memory: string | null = null;
  let notice: string | null = null;
  try {
    memory = storage.getItem(TOKEN_KEY);
  } catch {
    // nothing readable: start signed out
  }

  function notify(): void {
    for (const listener of [...listeners]) listener();
  }

  return {
    get: () => memory,
    set(token) {
      memory = token;
      notice = null;
      try {
        storage.setItem(TOKEN_KEY, token);
      } catch {
        // kept in memory only
      }
      notify();
    },
    clear(reason) {
      memory = null;
      notice = reason ?? null;
      try {
        storage.removeItem(TOKEN_KEY);
      } catch {
        // a stale copy may survive in storage; this session is signed out regardless
      }
      notify();
    },
    getNotice: () => notice,
    subscribe(listener) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
