// @vitest-environment node
// M32: the callback at /auth/callback/{provider}. Only the API call is replaced; the request,
// response and cookies are Next's own.
import { NextRequest } from "next/server";
import { expect, test, vi } from "vitest";
import { ApiError } from "../lib/api-client";
import { handleCallback } from "../lib/callback";
import { signInCookie, SIGNIN_COOKIE } from "../lib/oidc-view";
import { TOKEN_COOKIE } from "../lib/session";

const STATE = "Zm9vYmFyYmF6cXV4cXV1eGNvcmdlZ3JhdWx0Z2FycGx5";
const NOW = new Date("2026-12-03T12:00:00Z");

function request(path: string, cookie?: string): NextRequest {
  const headers = cookie ? { cookie: `${SIGNIN_COOKIE}=${cookie}` } : undefined;
  return new NextRequest(new URL(path, "https://gawe.example.test"), { headers });
}

function finishing(answer: () => Promise<{ session_token: string; expires_at: string }>) {
  return vi.fn(answer);
}

const ok = () =>
  finishing(async () => ({ session_token: "gs_session", expires_at: "2026-12-03T13:00:00Z" }));

test("a good response finishes at the API and sets the session cookie for the session's life", async () => {
  const finish = ok();
  const response = await handleCallback(
    request(`/auth/callback/acme?code=c1&state=${STATE}&iss=https%3A%2F%2Fidp`, signInCookie("acme", STATE)),
    "acme",
    { finish, secure: true, now: () => NOW },
  );
  expect(finish).toHaveBeenCalledWith({ provider: "acme", code: "c1", state: STATE, iss: "https://idp" });
  expect(response.status).toBe(303);
  expect(response.headers.get("location")).toBe("https://gawe.example.test/runs");
  const session = response.cookies.get(TOKEN_COOKIE);
  expect(session?.value).toBe("gs_session");
  expect(session).toMatchObject({ httpOnly: true, sameSite: "lax", path: "/", secure: true, maxAge: 3600 });
  // The state cookie is deleted.
  expect(response.cookies.get(SIGNIN_COOKIE)).toMatchObject({ value: "", maxAge: 0, path: "/auth/callback" });
});

test.each([
  ["no state cookie", `/auth/callback/acme?code=c&state=${STATE}`, undefined, "no_cookie"],
  ["a mismatched state", `/auth/callback/acme?code=c&state=${STATE}`, signInCookie("acme", "A".repeat(43)), "wrong_state"],
  ["another provider's cookie", `/auth/callback/acme?code=c&state=${STATE}`, signInCookie("other", STATE), "wrong_provider"],
  ["the provider refusing", `/auth/callback/acme?error=access_denied&state=${STATE}`, signInCookie("acme", STATE), "provider_error"],
])("%s stops before the API is called", async (_name, path, cookie, reason) => {
  const finish = ok();
  const response = await handleCallback(request(path, cookie), "acme", { finish, secure: false });
  expect(finish).not.toHaveBeenCalled();
  expect(response.headers.get("location")).toBe(`https://gawe.example.test/login?error=${reason}`);
  expect(response.cookies.get(TOKEN_COOKIE)).toBeUndefined();
  expect(response.cookies.get(SIGNIN_COOKIE)?.maxAge).toBe(0);
});

test.each([
  [new ApiError(401, "sign_in_refused", "sign-in refused"), "refused"],
  [new ApiError(0, "unreachable", "down"), "unreachable"],
  [new ApiError(500, "internal_error", "boom"), "failed"],
])("an API refusal sets no session (%s)", async (error, reason) => {
  const finish = finishing(async () => {
    throw error;
  });
  const response = await handleCallback(
    request(`/auth/callback/acme?code=c&state=${STATE}`, signInCookie("acme", STATE)),
    "acme",
    { finish, secure: false },
  );
  expect(response.headers.get("location")).toBe(`https://gawe.example.test/login?error=${reason}`);
  expect(response.cookies.get(TOKEN_COOKIE)).toBeUndefined();
});

test("a refusal carrying the provider's sign-out address goes there, with no session", async () => {
  const signout = "https://idp.example.test/logout?id_token_hint=t&post_logout_redirect_uri=x";
  const finish = finishing(async () => {
    throw new ApiError(401, "sign_in_refused", "sign-in refused", [], signout);
  });
  const response = await handleCallback(
    request(`/auth/callback/acme?code=c&state=${STATE}`, signInCookie("acme", STATE)),
    "acme",
    { finish, secure: false },
  );
  expect(response.status).toBe(303);
  expect(response.headers.get("location")).toBe(signout);
  expect(response.cookies.get(TOKEN_COOKIE)).toBeUndefined();
  expect(response.cookies.get(SIGNIN_COOKIE)?.maxAge).toBe(0);
});

test.each([
  ["javascript:alert(1)", 401],
  ["https://idp.example.test/logout", 500],
])("an address that isn't http(s), or not on a refusal, is ignored (%s, %d)", async (address, status) => {
  const finish = finishing(async () => {
    throw new ApiError(status, "x", "x", [], address);
  });
  const response = await handleCallback(
    request(`/auth/callback/acme?code=c&state=${STATE}`, signInCookie("acme", STATE)),
    "acme",
    { finish, secure: false },
  );
  expect(response.headers.get("location")).toMatch(/^https:\/\/gawe\.example\.test\/login\?error=/);
});

test("an already-ended session sets a cookie that ends at once", async () => {
  const finish = finishing(async () => ({ session_token: "gs_s", expires_at: "2026-12-03T11:00:00Z" }));
  const response = await handleCallback(
    request(`/auth/callback/acme?code=c&state=${STATE}`, signInCookie("acme", STATE)),
    "acme",
    { finish, secure: false, now: () => NOW },
  );
  expect(response.cookies.get(TOKEN_COOKIE)?.maxAge).toBe(0);
});
