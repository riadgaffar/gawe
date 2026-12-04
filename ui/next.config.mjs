/** @type {import('next').NextConfig} */
const nextConfig = {
  poweredByHeader: false,
  // `next dev` would otherwise write ui/AGENTS.md on every start.
  agentRules: false,
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          // same-origin, not no-referrer: under no-referrer browsers send `Origin: null` on POSTs,
          // and Next.js refuses a server action whose Origin doesn't match the host. Other sites
          // (the sign-in provider included) still get no referrer.
          { key: "Referrer-Policy", value: "same-origin" },
        ],
      },
    ];
  },
};
export default nextConfig;
