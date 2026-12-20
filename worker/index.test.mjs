import assert from "node:assert/strict";
import test from "node:test";

import worker from "./index.js";

function testEnv() {
  const points = [];
  const leads = [];
  return {
    points,
    leads,
    env: {
      CAMPAIGN_CLICKS: {
        writeDataPoint(point) {
          points.push(point);
        },
      },
      ANALYTICS_SQL: {
        async query() {
          return {
            data: [
              { content: "agent_tools", clicks: 3, unique_visitors: 2 },
            ],
          };
        },
      },
      CAMPAIGN_STATS_TOKEN: "test-token",
      JIRA_DEMAND_LEADS: {
        async put(key, value, options) {
          leads.push({ key, value: JSON.parse(value), options });
        },
      },
      ASSETS: {
        async fetch() {
          return new Response("asset");
        },
      },
    },
  };
}

test("tracks the agent campaign and redirects to the attributed GitHub URL", async () => {
  const { env, points } = testEnv();
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/go/reddit-agents/", {
      headers: { referer: "https://www.reddit.com/r/codex/" },
    }),
    env,
  );

  assert.equal(response.status, 302);
  assert.match(response.headers.get("location"), /utm_content=agent_tools/);
  assert.match(response.headers.get("set-cookie"), /^tt_anon=/);
  assert.equal(points.length, 1);
  assert.equal(points[0].blobs[1], "agent_tools");
  assert.equal(points[0].blobs[3], "www.reddit.com");
});

test("reuses the anonymous first-party visitor cookie", async () => {
  const { env, points } = testEnv();
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/go/reddit-jira", {
      headers: { cookie: "tt_anon=visitor-123" },
    }),
    env,
  );

  assert.equal(response.status, 302);
  assert.equal(response.headers.get("set-cookie"), null);
  assert.equal(points[0].blobs[1], "jira_continuity");
  assert.equal(points[0].blobs[4], "visitor-123");
});

test("returns aggregate stats without exposing visitor identifiers", async () => {
  const { env } = testEnv();
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/api/campaign-stats", {
      headers: { authorization: "Bearer test-token" },
    }),
    env,
  );
  const body = await response.json();

  assert.equal(response.status, 200);
  assert.deepEqual(body.routes, [
    { content: "agent_tools", clicks: 3, unique_visitors: 2 },
  ]);
  assert.doesNotMatch(JSON.stringify(body), /visitor-123/);
});

test("keeps campaign statistics private", async () => {
  const { env } = testEnv();
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/api/campaign-stats"),
    env,
  );

  assert.equal(response.status, 401);
});

test("does not count bot previews or HEAD requests", async () => {
  const { env, points } = testEnv();
  await worker.fetch(
    new Request("https://ticketterminal.dev/go/reddit-agents", {
      headers: { "user-agent": "redditbot/1.0" },
    }),
    env,
  );
  await worker.fetch(
    new Request("https://ticketterminal.dev/go/reddit-agents", {
      method: "HEAD",
    }),
    env,
  );

  assert.equal(points.length, 0);
});

test("passes unrelated requests through to static assets", async () => {
  const { env } = testEnv();
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/assets/ticket-terminal-demo.mp4"),
    env,
  );

  assert.equal(await response.text(), "asset");
});

test("stores qualified Jira leads with a 90-day TTL and alerts both recipients", async () => {
  const { env, points, leads } = testEnv();
  const emails = [];
  const pending = [];
  env.JIRA_LEAD_ALERT_RECIPIENTS = "owner@example.com, ops@example.com";
  env.JIRA_LEAD_EMAIL = {
    async send(message) {
      assert.equal(leads.length, 1);
      emails.push(message);
    },
  };
  const response = await worker.fetch(
    new Request("https://ticketterminal.dev/api/jira-demand-leads", {
      method: "POST",
      headers: {
        origin: "https://ticketterminal.dev",
        "content-type": "application/json",
        "user-agent": "Mozilla/5.0",
      },
      body: JSON.stringify({
        email: "buyer@example.com",
        jira_seats: "42",
        jira_plan: "premium",
        migration_goal: "replace",
        started_at: String(Date.now() - 5000),
        utm_source: "reddit",
        utm_campaign: "jira_exit",
        landing_path: "/jira-alternative/",
      }),
    }),
    env,
    { waitUntil: (promise) => pending.push(promise) },
  );

  await Promise.all(pending);
  assert.deepEqual(emails.map(({ to }) => to), ["owner@example.com", "ops@example.com"]);
  assert.match(emails[0].text, /Work email: buyer@example\.com/);
  assert.match(emails[1].text, /Campaign: jira_exit/);
  assert.equal(response.status, 201);
  assert.equal(leads.length, 1);
  assert.equal(leads[0].value.email, "buyer@example.com");
  assert.equal(leads[0].value.jira_seats, 42);
  assert.equal(leads[0].options.expirationTtl, 60 * 60 * 24 * 90);
  assert.equal(points.at(-1).blobs[0], "jira_alternative_demand_nov_2026");
  assert.equal(points.at(-1).doubles[1], 42);
});

test("rejects cross-origin and implausibly fast lead submissions", async () => {
  const { env, leads } = testEnv();
  const crossOrigin = await worker.fetch(
    new Request("https://ticketterminal.dev/api/jira-demand-leads", {
      method: "POST",
      headers: { origin: "https://attacker.example", "content-type": "application/json" },
      body: "{}",
    }),
    env,
  );
  const tooFast = await worker.fetch(
    new Request("https://ticketterminal.dev/api/jira-demand-leads", {
      method: "POST",
      headers: {
        origin: "https://ticketterminal.dev",
        "content-type": "application/json",
        "user-agent": "Mozilla/5.0",
      },
      body: JSON.stringify({
        email: "buyer@example.com",
        jira_seats: "20",
        jira_plan: "standard",
        migration_goal: "replace",
        started_at: String(Date.now()),
      }),
    }),
    env,
  );

  assert.equal(crossOrigin.status, 403);
  assert.equal(tooFast.status, 400);
  assert.equal(leads.length, 0);
});
