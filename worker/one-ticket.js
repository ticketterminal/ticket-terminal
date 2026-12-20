const variants = new Set([
  "a_context", "b_cost", "c_jira",
  "a_context_video", "b_cost_video", "c_jira_video",
  "half_demo",
]);
const events = new Map([
  ["/one-ticket/arrival", "page_arrival"],
  ["/one-ticket/clone-intent", "copy_clone_command"],
  ["/one-ticket/github-outbound", "github_outbound_click"],
]);

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const event = events.get(url.pathname);
    if (!event) return env.ASSETS.fetch(request);
    if (request.method !== "POST") return new Response(null, { status: 405, headers: { Allow: "POST" } });
    if (request.headers.get("Origin") !== url.origin) return new Response(null, { status: 403 });

    const variant = url.searchParams.get("variant");
    const source = url.searchParams.get("source");
    if (!variants.has(variant) || !["reddit", "qa"].includes(source)) {
      return new Response(null, { status: 400 });
    }

    env.CLONE_INTENT.writeDataPoint({
      indexes: [variant],
      blobs: [event, variant, source],
      doubles: [1],
    });
    return new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } });
  },
};
