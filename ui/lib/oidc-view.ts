// M32: what the UI decides itself during an OIDC sign-in, as plain functions so they can be
// tested without Next. The API makes every decision that matters (design D1); the UI binds the
// sign-in to this browser (the state cookie) and to the provider in the callback's path.

/** The short cookie that ties a sign-in to this browser: the provider and the state. */
export const SIGNIN_COOKIE = "gawe_signin";
export const SIGNIN_COOKIE_PATH = "/auth/callback";
export const SIGNIN_COOKIE_SECONDS = 10 * 60; // the API's sign-in requests last ten minutes

const PROVIDER = /^[a-z][a-z0-9_-]{0,63}$/;
const STATE = /^[A-Za-z0-9_-]{16,512}$/;
const MAX_CODE = 4096;
const MAX_ISS = 2048;

/** A provider as `GET /v1/auth/providers` lists it. `signout_url` is the provider's own
 * sign-out page, or null when it publishes none. */
export type Provider = { name: string; display_name: string; signout_url?: string | null };

export function isProviderName(value: string): boolean {
  return PROVIDER.test(value);
}

/** The cookie's value. Neither part can contain ":", so it splits back unambiguously. */
export function signInCookie(provider: string, state: string): string {
  if (!PROVIDER.test(provider) || !STATE.test(state)) throw new Error("not a sign-in");
  return `${provider}:${state}`;
}

/** Equal strings, compared in time that doesn't depend on where they first differ. */
export function sameText(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export type CallbackRefusal =
  | "provider_error" // the provider said no (the person cancelled, or it refused)
  | "no_cookie" // no sign-in started in this browser, or it is over ten minutes old
  | "wrong_provider" // the response arrived at another provider's callback
  | "wrong_state" // the state isn't the one this browser started with
  | "bad_response"; // no code, or values too long to be real

export type CallbackCheck =
  | { ok: true; provider: string; code: string; state: string; iss?: string }
  | { ok: false; reason: CallbackRefusal };

/**
 * Checks a provider's response at `/auth/callback/{provider}` against this browser's cookie.
 * The provider comes from the path; the API then checks it against its own stored request.
 */
export function checkCallback(
  pathProvider: string,
  query: URLSearchParams,
  cookie: string | undefined,
): CallbackCheck {
  if (query.has("error")) return { ok: false, reason: "provider_error" };
  if (!cookie) return { ok: false, reason: "no_cookie" };
  const split = cookie.indexOf(":");
  const cookieProvider = split > 0 ? cookie.slice(0, split) : "";
  const cookieState = split > 0 ? cookie.slice(split + 1) : "";
  if (!PROVIDER.test(pathProvider) || !sameText(cookieProvider, pathProvider)) {
    return { ok: false, reason: "wrong_provider" };
  }
  const state = query.get("state") ?? "";
  if (!STATE.test(state) || !sameText(cookieState, state)) return { ok: false, reason: "wrong_state" };
  const code = query.get("code") ?? "";
  const iss = query.get("iss");
  if (!code || code.length > MAX_CODE || (iss !== null && (!iss || iss.length > MAX_ISS))) {
    return { ok: false, reason: "bad_response" };
  }
  return { ok: true, provider: pathProvider, code, state, ...(iss !== null ? { iss } : {}) };
}

/** The session cookie's lifetime: until the API's session ends, never longer. */
export function sessionMaxAge(expiresAt: string, now: Date = new Date()): number {
  const end = Date.parse(expiresAt);
  if (Number.isNaN(end)) return 0;
  return Math.max(0, Math.floor((end - now.getTime()) / 1000));
}

/** What the sign-in page says after a redirect back to it. Never a value from the provider. */
export function loginNotice(params: { error?: string; signed_out?: string }): string | null {
  if (params.signed_out) return "You are signed out of GAWE.";
  switch (params.error) {
    case undefined:
      return null;
    case "signed_out":
      return "Your session ended. Sign in again to continue.";
    case "provider_error":
      return "The sign-in was cancelled or refused at the provider.";
    case "no_cookie":
      return "The sign-in took too long, or started in another browser. Try again.";
    case "refused":
      return "That account can't sign in to GAWE. Ask an administrator for an invitation.";
    case "refused_signed_out":
      return (
        "That account can't sign in to GAWE. Ask an administrator for an invitation. " +
        "You were also signed out of the sign-in provider, so you can sign in as someone else."
      );
    case "unreachable":
      return "Cannot reach the GAWE API. Try again shortly.";
    default:
      return "The sign-in couldn't be completed. Try again.";
  }
}

/** After GAWE's sign-out: each provider, and a link to its own sign-out page if it has one.
 * GAWE's sign-out ends only GAWE's session (design D8); the provider's stays open in this browser,
 * so signing in again may not ask for a password. Only an http(s) address becomes a link. */
export function providerSignOuts(
  providers: Provider[],
): { name: string; display_name: string; href: string | null }[] {
  return providers.map((p) => ({ name: p.name, display_name: p.display_name, href: webAddress(p.signout_url) }));
}

/** An http(s) address as text, or null for anything else. */
export function webAddress(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:" ? url.toString() : null;
  } catch {
    return null;
  }
}

/** Whether a stream's `end` event says the caller's session or token ended. */
export function endedSignedOut(data: string): boolean {
  try {
    return (JSON.parse(data) as { status?: unknown }).status === "signed_out";
  } catch {
    return false;
  }
}
