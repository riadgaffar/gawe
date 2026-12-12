// M32: the provider's redirect back, at /auth/callback/{provider} (design D1, D8).
// 1. Checks this browser's state cookie: same provider as the path, same state.
// 2. Deletes that cookie, whatever happens next.
// 3. Sends the provider from the path, the code, the state and `iss` to the API, which checks
//    them against its own stored request before the code goes anywhere.
// 4. Sets the session cookie for as long as the GAWE session lasts, and goes to /runs.
// Refused after the provider signed the person in, with a provider that opted in: goes to the
// provider's sign-out page instead, which ends that session and comes back to /login/refused.
import { NextResponse, type NextRequest } from "next/server";
import { ApiError, type SignInFinish } from "./api-client";
import {
  checkCallback,
  sessionMaxAge,
  SIGNIN_COOKIE,
  SIGNIN_COOKIE_PATH,
  webAddress,
} from "./oidc-view";
import { TOKEN_COOKIE } from "./session";

export type FinishSignIn = (input: {
  provider: string;
  code: string;
  state: string;
  iss?: string;
}) => Promise<SignInFinish>;

export async function handleCallback(
  request: NextRequest,
  provider: string,
  deps: { finish: FinishSignIn; secure: boolean; now?: () => Date },
): Promise<NextResponse> {
  const go = (path: string): NextResponse => {
    const response = NextResponse.redirect(new URL(path, request.url), 303);
    response.cookies.set(SIGNIN_COOKIE, "", { path: SIGNIN_COOKIE_PATH, maxAge: 0 });
    return response;
  };
  const leave = (address: string): NextResponse => {
    const response = NextResponse.redirect(address, 303);
    response.cookies.set(SIGNIN_COOKIE, "", { path: SIGNIN_COOKIE_PATH, maxAge: 0 });
    return response;
  };
  const check = checkCallback(
    provider,
    request.nextUrl.searchParams,
    request.cookies.get(SIGNIN_COOKIE)?.value,
  );
  if (!check.ok) return go(`/login?error=${check.reason}`);
  let signed: SignInFinish;
  try {
    signed = await deps.finish({
      provider: check.provider,
      code: check.code,
      state: check.state,
      ...(check.iss !== undefined ? { iss: check.iss } : {}),
    });
  } catch (error) {
    const signout =
      error instanceof ApiError && error.status === 401 ? webAddress(error.signoutUrl) : null;
    if (signout) return leave(signout);
    const reason =
      error instanceof ApiError && error.status === 0
        ? "unreachable"
        : error instanceof ApiError && error.status === 401
          ? "refused"
          : "failed";
    return go(`/login?error=${reason}`);
  }
  const response = go("/runs");
  response.cookies.set(TOKEN_COOKIE, signed.session_token, {
    httpOnly: true,
    sameSite: "lax",
    path: "/",
    secure: deps.secure,
    maxAge: sessionMaxAge(signed.expires_at, deps.now?.() ?? new Date()),
  });
  return response;
}
