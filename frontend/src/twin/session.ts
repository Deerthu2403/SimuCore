import { create } from "zustand";

/** The signed-in user. The session itself is an HttpOnly cookie the page cannot read; the page
 *  only learns who it is from /api/v2/auth/me. */
export type Role = "viewer" | "operator" | "engineer" | "admin";
export interface Me {
  username: string;
  role: Role;
  can: { simulate: boolean; audit: boolean; decide: boolean };
}

interface Store {
  me: Me | null;
  state: "checking" | "signed-out" | "signed-in";
  error: string | null;
  busy: boolean;
}

export const useSession = create<Store>(() => ({ me: null, state: "checking", error: null, busy: false }));

const HEADER = { "X-Requested-With": "simucore" };

/** Every changing request carries the anti-forgery header; an expired session sends the user
 *  back to the sign-in. Installed once, before anything else runs. */
export function installFetchGuard(): void {
  const original = window.fetch.bind(window);
  window.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const same = url.startsWith("/") || url.startsWith(location.origin);
    const method = (init.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    if (same && method !== "GET" && method !== "HEAD") {
      init = { ...init, headers: { ...(init.headers as Record<string, string> | undefined), ...HEADER } };
    }
    const r = await original(input, init);
    if (same && r.status === 401 && !url.includes("/api/v2/auth/") && useSession.getState().state === "signed-in") {
      useSession.setState({ state: "signed-out", me: null, error: "Your session has ended. Please sign in again." });
    }
    return r;
  };
}

export async function whoAmI(): Promise<void> {
  try {
    const r = await fetch("/api/v2/auth/me");
    if (r.ok) useSession.setState({ me: (await r.json()) as Me, state: "signed-in", error: null });
    else useSession.setState({ me: null, state: "signed-out" });
  } catch {
    useSession.setState({ me: null, state: "signed-out", error: "The backend cannot be reached." });
  }
}

export async function signIn(username: string, password: string): Promise<void> {
  useSession.setState({ busy: true, error: null });
  try {
    const r = await fetch("/api/v2/auth/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username, password }) });
    if (r.status === 429) useSession.setState({ error: "Too many failed attempts. Wait five minutes." });
    else if (!r.ok) useSession.setState({ error: "Wrong user name or password." });
    else await whoAmI();
  } catch {
    useSession.setState({ error: "The backend cannot be reached." });
  } finally {
    useSession.setState({ busy: false });
  }
}

export async function signOut(): Promise<void> {
  try {
    await fetch("/api/v2/auth/logout", { method: "POST" });
  } finally {
    location.reload(); // nothing of the twin stays on the page
  }
}

export const can = (what: keyof Me["can"]) => !!useSession.getState().me?.can[what];
export const useCan = (what: keyof Me["can"]) => useSession((s) => !!s.me?.can[what]);
