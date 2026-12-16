export const TOKEN_KEY = "home-budgeter.token";

type TokenStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">;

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
 * The one place that reads, writes and clears the token. Storage throws in some private
 * modes, so every call is guarded and a copy is kept in memory, which keeps the session
 * working until the tab closes.
 */
export function createTokenStore(storage: TokenStorage): TokenStore {
  const listeners = new Set<() => void>();
  let memory: string | null = null;
  let notice: string | null = null;

  function read(): string | null {
    try {
      return storage.getItem(TOKEN_KEY);
    } catch {
      return memory;
    }
  }

  function notify(): void {
    for (const listener of [...listeners]) listener();
  }

  return {
    get: read,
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
        // nothing stored to remove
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
