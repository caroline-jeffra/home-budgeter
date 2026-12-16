import { useEffect, useState } from "react";
import type { Api } from "./api/client.ts";
import { describeError } from "./api/errors.ts";
import type { components } from "./api/schema";

type Account = components["schemas"]["AccountRead"];

type State =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "loaded"; accounts: Account[] };

export function AccountsList({ api }: { api: Api }) {
  const [state, setState] = useState<State>({ status: "loading" });

  useEffect(() => {
    let current = true;
    api
      .GET("/v1/accounts")
      .then(({ data, error, response }) => {
        if (!current) return;
        setState(
          data !== undefined
            ? { status: "loaded", accounts: data }
            : { status: "error", message: describeError(error, response) },
        );
      })
      .catch((cause: unknown) => {
        if (!current) return;
        setState({ status: "error", message: cause instanceof Error ? cause.message : "Request failed" });
      });
    return () => {
      current = false;
    };
  }, [api]);

  if (state.status === "loading") return <p>Loading accounts…</p>;
  if (state.status === "error") return <p role="alert">{state.message}</p>;
  if (state.accounts.length === 0) return <p>No accounts yet.</p>;
  return (
    <table>
      <thead>
        <tr>
          <th>Name</th>
          <th>Bank</th>
          <th>IBAN</th>
        </tr>
      </thead>
      <tbody>
        {state.accounts.map((account) => (
          <tr key={account.id}>
            <td>{account.name}</td>
            <td>{account.bank_name}</td>
            <td>{account.iban ?? "-"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
