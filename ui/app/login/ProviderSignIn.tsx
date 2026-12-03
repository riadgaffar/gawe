import { beginSignIn } from "@/app/actions";
import type { Provider } from "@/lib/oidc-view";

/** M32: one button per provider. Each starts a sign-in there; nothing is typed here. */
export function ProviderSignIn({ providers }: { providers: Provider[] }) {
  if (providers.length === 0) return <p>No sign-in providers are configured.</p>;
  return (
    <div className="stack">
      {providers.map((p) => (
        <form key={p.name} action={beginSignIn}>
          <input type="hidden" name="provider" value={p.name} />
          <button type="submit">Sign in with {p.display_name}</button>
        </form>
      ))}
    </div>
  );
}
