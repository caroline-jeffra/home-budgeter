import { useState, type FormEvent } from "react";

interface Props {
  notice: string | null;
  onSubmit: (token: string) => void;
}

export function TokenForm({ notice, onSubmit }: Props) {
  const [value, setValue] = useState("");
  const token = value.trim();

  function submit(event: FormEvent) {
    event.preventDefault();
    if (token !== "") onSubmit(token);
  }

  return (
    <form onSubmit={submit}>
      <h2>Enter your API token</h2>
      {notice !== null && <p role="alert">{notice}</p>}
      <label>
        API token
        <input
          type="password"
          autoComplete="off"
          value={value}
          onChange={(event) => {
            setValue(event.target.value);
          }}
        />
      </label>
      <button type="submit" disabled={token === ""}>
        Save token
      </button>
    </form>
  );
}
