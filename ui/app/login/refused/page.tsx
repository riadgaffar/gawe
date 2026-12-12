// Where a provider that opted in (`refused_return_uri`) sends a person GAWE refused, once it has
// ended their session there. Registered at the provider as a post-logout redirect.
import { SignIn } from "../SignIn";

export const dynamic = "force-dynamic";

export default async function RefusedPage() {
  return SignIn({ params: { error: "refused_signed_out" } });
}
