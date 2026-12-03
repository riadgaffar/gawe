"use client";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { endedSignedOut } from "@/lib/oidc-view";

/**
 * Re-renders the page when the run's audit stream reports something new. Renders nothing.
 * M32: a `signed_out` end sends the person to sign in. When the browser gives up on the
 * stream (a reconnect answered 401), the page is rendered again, and an ended session sends
 * the person to sign in from there.
 */
export function LiveRefresh({ runId, finished }: { runId: string; finished: boolean }) {
  const router = useRouter();
  useEffect(() => {
    if (finished) return;
    const source = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = () => {
      clearTimeout(timer);
      timer = setTimeout(() => router.refresh(), 150); // coalesce bursts of events
    };
    source.addEventListener("audit", refresh);
    source.addEventListener("end", (event) => {
      source.close();
      if (endedSignedOut((event as MessageEvent<string>).data)) {
        window.location.assign("/login?error=signed_out");
        return;
      }
      refresh();
    });
    source.addEventListener("error", () => {
      if (source.readyState === EventSource.CLOSED) refresh();
    });
    return () => {
      clearTimeout(timer);
      source.close();
    };
  }, [runId, finished, router]);
  return null;
}
