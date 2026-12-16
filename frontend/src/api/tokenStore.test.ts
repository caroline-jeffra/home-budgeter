import { createTokenStore } from "./tokenStore.ts";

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
});
