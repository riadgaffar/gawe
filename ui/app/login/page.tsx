import { SignIn, type Params } from "./SignIn";

export const dynamic = "force-dynamic";

export default async function LoginPage({ searchParams }: { searchParams: Promise<Params> }) {
  return SignIn({ params: await searchParams });
}
