import { useState, type FormEvent } from "react";
import { decodeTokenUser, roleLabel } from "../format";

const JWT_SHAPE = /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/;

export function LoginGate({ onToken }: { onToken: (token: string) => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const previewUser = decodeTokenUser(value);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const token = value.trim();
    if (!JWT_SHAPE.test(token)) {
      setError("That does not look like an access token.");
      return;
    }
    onToken(token);
  };

  return (
    <main className="login">
      <form className="login-card" onSubmit={submit}>
        <h1>
          <span className="brand-logo-badge" aria-hidden="true">E</span>
          SOP Execution Console
        </h1>
        <p className="muted">
          Paste an access token from <code>tokens.txt</code> or <code>scripts/run_full_console.py</code>. Production sign-in goes through the identity provider.
        </p>
        <label htmlFor="token">Access token</label>
        <textarea
          id="token"
          rows={4}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          autoComplete="off"
          spellCheck={false}
        />
        {previewUser && (
          <p className="login-token-preview muted" role="status">
            Detected account: <strong className="mono">{previewUser.user_id}</strong> · {roleLabel(previewUser.roles)} · Clearance L{previewUser.clearance}
          </p>
        )}
        {error && (
          <p role="alert" className="error-text">
            {error}
          </p>
        )}
        <button type="submit" className="primary">
          Sign in
        </button>
      </form>
    </main>
  );
}
