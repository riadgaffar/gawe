// M32: one callback per provider, registered with that provider alone (the mix-up defence).
import type { NextRequest } from "next/server";
import { handleCallback } from "@/lib/callback";
import { authClient, cookieSecure } from "@/lib/session";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest, { params }: { params: Promise<{ provider: string }> }) {
  const { provider } = await params;
  return handleCallback(request, provider, {
    finish: (input) => authClient().finish(input),
    secure: cookieSecure(),
  });
}
