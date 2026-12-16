import { TOKEN_KEY, browserStorage, createTokenStore } from "./tokenStore.ts";

function throwingStorage(): Storage {
  const fail = () => {
    throw new DOMException("denied", "SecurityError");
  };
  return { getItem: fail, setItem: fail, removeItem: fail } as unknown as Storage;
}

describe("createTokenStore", () => {
  test("starts empty and round-trips a token through storage", () => {
    const store = createTokenStore(localStorage);
    expect(store.get()).toBeNull();
    store.set("abc");
    expect(store.get()).toBe("abc");
    expect(createTokenStore(localStorage).get()).toBe("abc");
  });

  test("clear removes the token and notifies subscribers", () => {
    const store = createTokenStore(localStorage);
    store.set("abc");
    const listener = vi.fn();
    store.subscribe(listener);
    store.clear();
    expect(store.get()).toBeNull();
    expect(localStorage.length).toBe(0);
    expect(listener).toHaveBeenCalledTimes(1);
  });

  test("an unsubscribed listener is not called again", () => {
    const store = createTokenStore(localStorage);
    const listener = vi.fn();
    const unsubscribe = store.subscribe(listener);
    unsubscribe();
    store.set("abc");
    expect(listener).not.toHaveBeenCalled();
  });

  test("a clear with a notice exposes it until the next token is set", () => {
    const store = createTokenStore(localStorage);
    store.set("abc");
    store.clear("expired");
    expect(store.getNotice()).toBe("expired");
    store.set("def");
    expect(store.getNotice()).toBeNull();
  });

  test("keeps working in memory when storage throws", () => {
    const store = createTokenStore(throwingStorage());
    expect(store.get()).toBeNull();
    store.set("abc");
    expect(store.get()).toBe("abc");
    store.clear();
    expect(store.get()).toBeNull();
  });

  test("a token stays signed in when only writing to storage throws", () => {
    const storage = {
      getItem: (key: string) => localStorage.getItem(key),
      setItem: () => {
        throw new DOMException("full", "QuotaExceededError");
      },
      removeItem: (key: string) => {
        localStorage.removeItem(key);
      },
    };
    const store = createTokenStore(storage);
    store.set("abc");
    expect(store.get()).toBe("abc");
  });

  test("sign-out works when only removing from storage throws", () => {
    localStorage.setItem(TOKEN_KEY, "abc");
    const storage = {
      getItem: (key: string) => localStorage.getItem(key),
      setItem: (key: string, value: string) => {
        localStorage.setItem(key, value);
      },
      removeItem: () => {
        throw new DOMException("denied", "SecurityError");
      },
    };
    const store = createTokenStore(storage);
    expect(store.get()).toBe("abc");
    const listener = vi.fn();
    store.subscribe(listener);
    store.clear("expired");
    expect(store.get()).toBeNull();
    expect(listener).toHaveBeenCalledTimes(1);
  });
});

describe("browserStorage", () => {
  test("a blocked localStorage property starts the store signed out instead of throwing", () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new DOMException("blocked", "SecurityError");
    });
    const store = createTokenStore(browserStorage);
    expect(store.get()).toBeNull();
    store.set("abc");
    expect(store.get()).toBe("abc");
    store.clear();
    expect(store.get()).toBeNull();
  });

  test("reads and writes window.localStorage", () => {
    const store = createTokenStore(browserStorage);
    store.set("abc");
    expect(localStorage.getItem(TOKEN_KEY)).toBe("abc");
  });
});
