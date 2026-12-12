import { demoGate } from "@/lib/demo";
import { loginNotice, type Provider } from "@/lib/oidc-view";
import { authClient } from "@/lib/session";
import { LoginForm } from "./LoginForm";
import { ProviderSignIn } from "./ProviderSignIn";
import { ProviderSignOut } from "./ProviderSignOut";

export type Params = { error?: string | string[]; signed_out?: string | string[] };

function first(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}

/** The sign-in page. `/login/refused` shows it after the provider signed a refused person out. */
export async function SignIn({ params }: { params: Params }) {
  const demo = await demoGate();
  // The API says which mode it runs in: providers in OIDC mode, 404 (null) in token mode.
  let providers: Provider[] | null = null;
  let unreachable = false;
  try {
    providers = await authClient().providers();
  } catch {
    unreachable = true;
  }
  const notice = unreachable
    ? loginNotice({ error: "unreachable" })
    : loginNotice({ error: first(params.error), signed_out: first(params.signed_out) });
  return (
    <main className="narrow">
      <h1>GAWE</h1>
      {notice && <p className="notice">{notice}</p>}
      {providers && (first(params.signed_out) || first(params.error) === "refused") && (
        <ProviderSignOut providers={providers} />
      )}
      {providers ? (
        <ProviderSignIn providers={providers} />
      ) : (
        !unreachable && (
          <>
            <p className="muted">
              Paste a dev token (printed by <code>make dev-tokens</code>). The token is kept in an
              httpOnly cookie and is never shown on screen again.
            </p>
            <LoginForm />
          </>
        )
      )}
      {demo && (
        <p>
          Running the demo? <a href="/demo">Open the Demo page</a> or{" "}
          <a href="/demo/people">sign in as one of its people</a>.
        </p>
      )}
    </main>
  );
}
