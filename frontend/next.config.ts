import type { NextConfig } from "next";

// FastAPI runs behind this Next.js server so the browser stays same-origin (no CORS needed).
const backendUrl = (
  process.env.BACKEND_URL ??
  process.env.NEXT_PUBLIC_API_URL ??
  "http://127.0.0.1:8000"
).replace(/\/$/, "");

const nextConfig: NextConfig = {
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  async redirects() {
    return [
      { source: "/workspace/full-sheet", destination: "/workspace", permanent: false },
    ];
  },
  async rewrites() {
    return [
      { source: "/healthz", destination: `${backendUrl}/healthz` },
      { source: "/api/:path*", destination: `${backendUrl}/api/:path*` },
    ];
  },
};

export default nextConfig;
