import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

const calls: { url: string; init: RequestInit }[] = [];
let status = 200;

beforeAll(async () => {
  const fake = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    calls.push({ url: String(input), init });
    return new Response("{}", { status });
  });
  vi.stubGlobal("location", { origin: "http://localhost:8080", host: "localhost:8080", protocol: "http:" });
  vi.stubGlobal("window", { fetch: fake });
  vi.stubGlobal("fetch", (...a: Parameters<typeof fetch>) => (window.fetch as typeof fetch)(...a));
  const { installFetchGuard } = await import("../twin/session");
  installFetchGuard();
});
afterEach(() => { calls.length = 0; status = 200; });

describe("fetch guard", () => {
  it("adds the anti-forgery header to changing same-origin requests only", async () => {
    await window.fetch("/api/v2/whatif/run", { method: "POST", headers: { "Content-Type": "application/json" } });
    await window.fetch("/api/v2/twin");
    await window.fetch("https://elsewhere.example/x", { method: "POST" });
    const h = (i: number) => (calls[i].init.headers ?? {}) as Record<string, string>;
    expect(h(0)["X-Requested-With"]).toBe("simucore");
    expect(h(0)["Content-Type"]).toBe("application/json");
    expect(h(1)["X-Requested-With"]).toBeUndefined();
    expect(h(2)["X-Requested-With"]).toBeUndefined();
  });
  it("sends the user back to sign-in when the session has ended", async () => {
    const { useSession } = await import("../twin/session");
    useSession.setState({ state: "signed-in", me: { username: "a", role: "viewer", can: { simulate: false, audit: false, decide: false } } });
    status = 401;
    await window.fetch("/api/v2/twin");
    expect(useSession.getState().state).toBe("signed-out");
    expect(useSession.getState().error).toMatch(/sign in again/);
  });
});
