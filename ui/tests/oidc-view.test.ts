import assert from "node:assert/strict";
import { test } from "node:test";
import {
  checkCallback,
  endedSignedOut,
  loginNotice,
  providerSignOuts,
  sameText,
  sessionMaxAge,
  signInCookie,
} from "../lib/oidc-view.ts";

const STATE = "Zm9vYmFyYmF6cXV4cXV1eGNvcmdlZ3JhdWx0Z2FycGx5";
const cookie = signInCookie("acme", STATE);

function query(values: Record<string, string>): URLSearchParams {
  return new URLSearchParams(values);
}

test("a matching cookie, provider and state pass, with iss when the provider sent it", () => {
  assert.deepEqual(checkCallback("acme", query({ code: "c1", state: STATE }), cookie), {
    ok: true,
    provider: "acme",
    code: "c1",
    state: STATE,
  });
  const withIss = checkCallback("acme", query({ code: "c1", state: STATE, iss: "https://i" }), cookie);
  assert.equal(withIss.ok && withIss.iss, "https://i");
});

test("a missing state cookie is refused", () => {
  assert.deepEqual(checkCallback("acme", query({ code: "c", state: STATE }), undefined), {
    ok: false,
    reason: "no_cookie",
  });
});

test("a state that isn't this browser's is refused", () => {
  const other = STATE.slice(0, -1) + "A";
  for (const state of [other, "", "short", STATE + "x"]) {
    const check = checkCallback("acme", query({ code: "c", state }), cookie);
    assert.deepEqual(check, { ok: false, reason: "wrong_state" }, state);
  }
});

test("a response at another provider's callback is refused", () => {
  const check = checkCallback("other", query({ code: "c", state: STATE }), cookie);
  assert.deepEqual(check, { ok: false, reason: "wrong_provider" });
  // A cookie for another provider, at this provider's callback, the same.
  const theirs = signInCookie("other", STATE);
  assert.deepEqual(checkCallback("acme", query({ code: "c", state: STATE }), theirs), {
    ok: false,
    reason: "wrong_provider",
  });
  assert.equal(checkCallback("ACME", query({ code: "c", state: STATE }), cookie).ok, false);
  assert.equal(checkCallback("acme", query({ code: "c", state: STATE }), STATE).ok, false);
});

test("a provider error, a missing code or an empty iss is refused", () => {
  const error = checkCallback("acme", query({ error: "access_denied", state: STATE }), cookie);
  assert.deepEqual(error, { ok: false, reason: "provider_error" });
  assert.deepEqual(checkCallback("acme", query({ state: STATE }), cookie), {
    ok: false,
    reason: "bad_response",
  });
  assert.deepEqual(checkCallback("acme", query({ code: "c", state: STATE, iss: "" }), cookie), {
    ok: false,
    reason: "bad_response",
  });
  const long = checkCallback("acme", query({ code: "x".repeat(5000), state: STATE }), cookie);
  assert.equal(long.ok, false);
});

test("the cookie refuses values that could be split another way", () => {
  assert.throws(() => signInCookie("Acme", STATE));
  assert.throws(() => signInCookie("acme", "a:b-but-longer-than-16"));
});

test("sameText compares whole strings", () => {
  assert.equal(sameText("abc", "abc"), true);
  assert.equal(sameText("abc", "abd"), false);
  assert.equal(sameText("abc", "ab"), false);
});

test("the session cookie lasts until the session ends, never longer", () => {
  const now = new Date("2026-12-03T12:00:00Z");
  assert.equal(sessionMaxAge("2026-12-03T13:00:00+00:00", now), 3600);
  assert.equal(sessionMaxAge("2026-12-03T12:00:30.900Z", now), 30);
  assert.equal(sessionMaxAge("2026-12-03T11:00:00Z", now), 0);
  assert.equal(sessionMaxAge("not a time", now), 0);
});

test("the sign-in page's notices are fixed text", () => {
  assert.equal(loginNotice({ signed_out: "1" }), "You are signed out of GAWE.");
  assert.match(loginNotice({ error: "signed_out" }) ?? "", /session ended/);
  assert.equal(loginNotice({}), null);
  assert.match(loginNotice({ error: "refused_signed_out" }) ?? "", /signed out of the sign-in provider/);
  const odd = loginNotice({ error: "<script>alert(1)</script>" }) ?? "";
  assert.ok(!odd.includes("script"));
});

test("after sign-out each provider is named, with a link only to an http(s) sign-out page", () => {
  const notes = providerSignOuts([
    { name: "keycloak", display_name: "Keycloak", signout_url: "http://localhost:8080/logout?client_id=gawe-ui" },
    { name: "none", display_name: "No link", signout_url: null },
    { name: "old", display_name: "Older API" },
    { name: "bad", display_name: "Bad", signout_url: "javascript:alert(1)" },
    { name: "junk", display_name: "Junk", signout_url: "not a url" },
  ]);
  assert.deepEqual(
    notes.map((n) => [n.display_name, n.href]),
    [
      ["Keycloak", "http://localhost:8080/logout?client_id=gawe-ui"],
      ["No link", null],
      ["Older API", null],
      ["Bad", null],
      ["Junk", null],
    ],
  );
});

test("a stream's end says signed_out only with that status", () => {
  assert.equal(endedSignedOut('{"status": "signed_out"}'), true);
  assert.equal(endedSignedOut('{"status": "completed"}'), false);
  assert.equal(endedSignedOut("not json"), false);
});
