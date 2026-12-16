import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App.tsx";
import { makeApi } from "./api/client.ts";
import { createTokenStore } from "./api/tokenStore.ts";

const account = { id: 1, name: "Joint", bank_name: "abn_amro", iban: "NL00BANK0123456789" };

function setup(respond: (request: Request) => Response | Promise<Response>) {
  const store = createTokenStore(localStorage);
  const requests: Request[] = [];
  const fetch = vi.fn(async (request: Request) => {
    requests.push(request);
    return respond(request);
  });
  const api = makeApi({ baseUrl: "http://localhost", store, fetch });
  render(<App api={api} store={store} />);
  return { store, requests, fetch };
}

async function enterToken(token: string) {
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("API token"), token);
  await user.click(screen.getByRole("button", { name: "Save token" }));
}

describe("the app", () => {
  test("shows the token form without a token and calls nothing", () => {
    const { fetch } = setup(() => Response.json([]));
    expect(screen.getByLabelText("API token")).toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
  });

  test("saves a trimmed token and lists accounts, sending it as a bearer token", async () => {
    const { requests } = setup(() => Response.json([account]));
    await enterToken("  secret  ");

    expect(await screen.findByText("Joint")).toBeInTheDocument();
    expect(screen.getByText("abn_amro")).toBeInTheDocument();
    expect(screen.getByText("NL00BANK0123456789")).toBeInTheDocument();
    expect(localStorage.getItem("home-budgeter.token")).toBe("secret");
    expect(requests[0]?.url).toBe("http://localhost/v1/accounts");
    expect(requests[0]?.headers.get("Authorization")).toBe("Bearer secret");
  });

  test("starts on the list when a token is already stored", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() => Response.json([account]));
    expect(await screen.findByText("Joint")).toBeInTheDocument();
  });

  test("shows a loading state before the response arrives", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() => new Promise<Response>(() => {}));
    expect(await screen.findByText("Loading accounts…")).toBeInTheDocument();
  });

  test("shows an empty state", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() => Response.json([]));
    expect(await screen.findByText("No accounts yet.")).toBeInTheDocument();
  });

  test("shows the error envelope's message", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() =>
      Response.json(
        { error: { code: "internal", message: "The database is on fire", details: null } },
        { status: 500 },
      ),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("The database is on fire");
  });

  test("shows the status for a non-JSON error such as a proxy 502", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() => new Response("<html>", { status: 502, statusText: "Bad Gateway" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("502 Bad Gateway");
  });

  test("a 401 clears the token and returns to the form with a message", async () => {
    localStorage.setItem("home-budgeter.token", "stale");
    setup(() =>
      Response.json(
        { error: { code: "unauthorized", message: "Missing or wrong token", details: null } },
        { status: 401 },
      ),
    );
    expect(await screen.findByLabelText("API token")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("rejected");
    expect(localStorage.getItem("home-budgeter.token")).toBeNull();
  });

  test("sign out clears the token and shows the form", async () => {
    localStorage.setItem("home-budgeter.token", "stored");
    setup(() => Response.json([account]));
    await screen.findByText("Joint");
    await userEvent.setup().click(screen.getByRole("button", { name: "Sign out" }));
    await waitFor(() => expect(screen.getByLabelText("API token")).toBeInTheDocument());
    expect(localStorage.getItem("home-budgeter.token")).toBeNull();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
