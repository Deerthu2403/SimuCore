import { useState } from "react";
import { signIn, useSession } from "../twin/session";
import { Icon } from "./Icon";

/** Nothing of the twin is shown or requested before sign-in. */
export function SignIn() {
  const { busy, error } = useSession();
  const [username, setUser] = useState("");
  const [password, setPassword] = useState("");
  return (
    <main className="signin" data-testid="signin">
      <form onSubmit={(e) => { e.preventDefault(); void signIn(username.trim(), password); }}>
        <h1><Icon name="layers" size={22} /> SimuCore</h1>
        <p className="muted">Digital twin of a simulated bank. Synthetic data only.</p>
        <label>User name<input autoComplete="username" value={username} onChange={(e) => setUser(e.target.value)} data-testid="signin-user" required /></label>
        <label>Password<input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} data-testid="signin-password" required /></label>
        {error && <p className="note warn" role="alert" data-testid="signin-error">{error}</p>}
        <button type="submit" className="btn text primary" disabled={busy || !username || !password} data-testid="signin-submit">{busy ? "Signing in…" : "Sign in"}</button>
        <p className="sub-note">Every sign-in and every action is recorded in the audit trail.</p>
      </form>
    </main>
  );
}
