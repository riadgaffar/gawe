import assert from "node:assert/strict";
import { test } from "node:test";
import nextConfig from "../next.config.mjs";

async function pageHeaders(): Promise<Record<string, string>> {
  assert.ok(nextConfig.headers, "next.config.mjs sets headers");
  const all = (await nextConfig.headers()).find((r) => r.source === "/(.*)");
  assert.ok(all, "a header rule covers every page");
  return Object.fromEntries(all.headers.map((h) => [h.key, h.value]));
}

test("referrers stay on this site, but same-site POSTs keep their Origin", async () => {
  // no-referrer would make browsers send `Origin: null` on a form POST made before the page's
  // script loads, and Next.js refuses that server action ("Invalid Server Actions request").
  assert.equal((await pageHeaders())["Referrer-Policy"], "same-origin");
});

test("pages keep the other security headers", async () => {
  const headers = await pageHeaders();
  assert.equal(headers["X-Content-Type-Options"], "nosniff");
  assert.equal(headers["X-Frame-Options"], "DENY");
});
