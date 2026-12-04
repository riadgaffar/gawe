import { providerSignOuts, type Provider } from "@/lib/oidc-view";

/** M32: shown after GAWE's sign-out. GAWE ended its own session only (design D8); the provider's
 * is still open in this browser, so the next "Sign in with" may not ask for a password. */
export function ProviderSignOut({ providers }: { providers: Provider[] }) {
  return (
    <div className="stack">
      {providerSignOuts(providers).map((p) => (
        <p key={p.name}>
          You may still be signed in to <strong>{p.display_name}</strong> in this browser, so
          signing in again may not ask for a password. On a shared computer, or to sign in as
          someone else, sign out there too:{" "}
          {p.href ? (
            <a href={p.href} rel="noreferrer">
              Sign out of {p.display_name}
            </a>
          ) : (
            <>use {p.display_name}&apos;s own sign-out.</>
          )}
        </p>
      ))}
    </div>
  );
}
