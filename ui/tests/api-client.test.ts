import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError, createClient, type FetchLike } from "../lib/api-client.ts";

function fake(status: number, body: unknown, seen: { url?: string; init?: RequestInit } = {}): FetchLike {
  return async (url, init) => {
    seen.url = url;
    seen.init = init;
    return new Response(typeof body === "string" ? body : JSON.stringify(body), { status });
  };
}

test("sends the bearer token and parses the body", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createClient({
    baseUrl: "http://api.test/",
    token: "tok",
    fetchImpl: fake(200, { user_id: "bob", tenant_id: "t1", roles: ["legal_reviewer"] }, seen),
  });
  const me = await client.me();
  assert.equal(me.user_id, "bob");
  assert.equal(seen.url, "http://api.test/v1/me");
  assert.equal((seen.init?.headers as Record<string, string>).Authorization, "Bearer tok");
});

test("posts JSON bodies with a content type", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createClient({ baseUrl: "http://a", token: "t", fetchImpl: fake(201, {}, seen) });
  await client.startRun({ objective: "o", profile: "p" });
  assert.equal(seen.init?.method, "POST");
  assert.equal(seen.init?.body, JSON.stringify({ objective: "o", profile: "p" }));
  assert.equal((seen.init?.headers as Record<string, string>)["Content-Type"], "application/json");
});

test("ids are url-encoded", async () => {
  const seen: { url?: string } = {};
  const client = createClient({ baseUrl: "http://a", token: "t", fetchImpl: fake(200, {}, seen) });
  await client.getRun("a/b?c");
  assert.equal(seen.url, "http://a/v1/runs/a%2Fb%3Fc");
});

for (const [status, code] of [
  [401, "unauthorized"],
  [403, "forbidden"],
  [404, "not_found"],
  [409, "conflict"],
] as const) {
  test(`maps ${status} to ApiError(${code})`, async () => {
    const client = createClient({
      baseUrl: "http://a",
      token: "t",
      fetchImpl: fake(status, { error: { code, message: "nope" } }),
    });
    await assert.rejects(client.listRuns(), (e: unknown) => {
      assert.ok(e instanceof ApiError);
      assert.equal(e.status, status);
      assert.equal(e.code, code);
      assert.equal(e.message, "nope");
      return true;
    });
  });
}

test("a non-JSON error body still gives a clean error", async () => {
  const client = createClient({ baseUrl: "http://a", token: "t", fetchImpl: fake(502, "<html>") });
  await assert.rejects(client.me(), (e: unknown) => e instanceof ApiError && e.status === 502);
});

test("network failure becomes an unreachable error without leaking details", async () => {
  const client = createClient({
    baseUrl: "http://a",
    token: "secret-token",
    fetchImpl: async () => {
      throw new Error("ECONNREFUSED secret-token");
    },
  });
  await assert.rejects(client.me(), (e: unknown) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.code, "unreachable");
    assert.ok(!e.message.includes("secret-token"));
    return true;
  });
});

test("hand-offs: listed, and marked at the run and step with the shown hash", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createClient({ baseUrl: "http://a", token: "t", fetchImpl: fake(200, [], seen) });
  await client.handoffs();
  assert.equal(seen.url, "http://a/v1/handoffs");
  await client.markHandoff("r/1", "sign", { outcome: "done", action_hash: "h", reference: "ENV-1" });
  assert.equal(seen.url, "http://a/v1/handoffs/r%2F1/sign");
  assert.equal(seen.init?.method, "POST");
  assert.equal(seen.init?.body, JSON.stringify({ outcome: "done", action_hash: "h", reference: "ENV-1" }));
});


test("undo reads and requests are scoped to encoded run and step; no editable rating is submitted", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createClient({ baseUrl: "http://a", token: "t", fetchImpl: fake(200, {}, seen) });
  await client.undoView("run/1", "write?x");
  assert.equal(seen.url, "http://a/v1/runs/run%2F1/steps/write%3Fx/undo");
  assert.equal(seen.init?.method, "GET");
  await client.requestUndo("run/1", "write?x");
  assert.equal(seen.url, "http://a/v1/runs/run%2F1/steps/write%3Fx/undo");
  assert.equal(seen.init?.method, "POST");
  assert.equal(seen.init?.body, "{}");
});

test("undo refusal keeps its code for a human-readable explanation", async () => {
  const client = createClient({ baseUrl: "http://a", token: "t",
    fetchImpl: fake(409, { error: { code: "already_undone", message: "already_undone" } }) });
  await assert.rejects(client.requestUndo("r", "s"), (e: unknown) =>
    e instanceof ApiError && e.code === "already_undone");
});

// -- M32: the sign-in calls ------------------------------------------------------------

import { createAuthClient } from "../lib/api-client.ts";

test("providers are null in token mode (404) and a list in OIDC mode", async () => {
  const tokenMode = createAuthClient({ baseUrl: "http://a", fetchImpl: fake(404, { error: {} }) });
  assert.equal(await tokenMode.providers(), null);
  const list = [{ name: "acme", display_name: "Acme" }];
  const oidc = createAuthClient({ baseUrl: "http://a", fetchImpl: fake(200, list) });
  assert.deepEqual(await oidc.providers(), list);
});

test("finishing a sign-in sends no token and the provider from the path", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createAuthClient({
    baseUrl: "http://a",
    fetchImpl: fake(200, { session_token: "gs_x", expires_at: "2026-12-03T13:00:00Z" }, seen),
  });
  await client.finish({ provider: "acme", code: "c", state: "s", iss: "https://i" });
  assert.equal(seen.url, "http://a/v1/auth/oidc/finish");
  assert.equal((seen.init?.headers as Record<string, string>).Authorization, undefined);
  assert.deepEqual(JSON.parse(String(seen.init?.body)), {
    provider: "acme",
    code: "c",
    state: "s",
    iss: "https://i",
  });
});

test("a refused finish keeps the provider's sign-out address, and only text", async () => {
  const refuse = (signout_url: unknown) =>
    createAuthClient({
      baseUrl: "http://a",
      fetchImpl: fake(401, { error: { code: "sign_in_refused", message: "m", signout_url } }),
    }).finish({ provider: "acme", code: "c", state: "s" });
  await assert.rejects(refuse("https://idp/logout?x=1"), (e: ApiError) => {
    assert.equal(e.status, 401);
    assert.equal(e.signoutUrl, "https://idp/logout?x=1");
    return true;
  });
  await assert.rejects(refuse({ url: "https://idp" }), (e: ApiError) => e.signoutUrl === null);
});

test("sign-out sends the token it ends and accepts token mode's 404", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  await createAuthClient({ baseUrl: "http://a", fetchImpl: fake(200, "", seen) }).signOut("gs_t");
  assert.equal((seen.init?.headers as Record<string, string>).Authorization, "Bearer gs_t");
  await createAuthClient({ baseUrl: "http://a", fetchImpl: fake(404, "") }).signOut("t");
  await assert.rejects(
    createAuthClient({ baseUrl: "http://a", fetchImpl: fake(500, "") }).signOut("t"),
  );
});

test("profile input metadata uses the authenticated, uncached API client", async () => {
  const seen: { url?: string; init?: RequestInit } = {};
  const client = createClient({ baseUrl: "http://api.test", token: "tok", fetchImpl: fake(200, { contract_review: "source" }, seen) });
  assert.deepEqual(await client.profileInputs(), { contract_review: "source" });
  assert.equal(seen.url, "http://api.test/v1/profile-inputs");
  assert.equal(seen.init?.cache, "no-store");
  assert.equal((seen.init?.headers as Record<string, string>).Authorization, "Bearer tok");
});
