const CAMPAIGNS = {
  "/go/reddit-agents": {
    content: "agent_tools",
    destination:
      "https://github.com/ticketterminal/ticket-terminal?utm_source=reddit&utm_medium=paid_social&utm_campaign=canonical_demo_nov_2026&utm_content=agent_tools#clone-and-run-locally",
  },
  "/go/reddit-jira": {
    content: "jira_continuity",
    destination:
      "https://github.com/ticketterminal/ticket-terminal?utm_source=reddit&utm_medium=paid_social&utm_campaign=canonical_demo_nov_2026&utm_content=jira_continuity#clone-and-run-locally",
  },
};

const VISITOR_COOKIE = "tt_anon";
const CAMPAIGN_NAME = "canonical_demo_nov_2026";
const JIRA_DEMAND_CAMPAIGN = "jira_alternative_demand_nov_2026";
const LEAD_RETENTION_SECONDS = 60 * 60 * 24 * 90;

function normalizePath(pathname) {
  return pathname.length > 1 ? pathname.replace(/\/+$/, "") : pathname;
}

function cookieValue(cookieHeader, name) {
  for (const pair of (cookieHeader || "").split(";")) {
    const [key, ...value] = pair.trim().split("=");
    if (key === name) return value.join("=");
  }
  return null;
}

function referrerHost(value) {
  if (!value) return "direct";
  try {
    return new URL(value).hostname || "direct";
  } catch {
    return "invalid";
  }
}

function hasAutomatedUserAgent(request) {
  const userAgent = request.headers.get("user-agent") || "";
  return /bot|crawler|spider|preview|facebookexternalhit|slackbot|discordbot/i.test(
    userAgent,
  );
}

function isAutomatedRequest(request) {
  return request.method !== "GET" || hasAutomatedUserAgent(request);
}

function sameOriginRequest(request) {
  const origin = request.headers.get("origin");
  if (!origin) return false;
  try {
    return new URL(origin).host === new URL(request.url).host;
  } catch {
    return false;
  }
}

function cleanText(value, maxLength) {
  if (typeof value !== "string") return "";
  return value.trim().slice(0, maxLength);
}

function validEmail(value) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value) && value.length <= 254;
}

async function sendLeadAlerts(env, lead) {
  const recipients = (env.JIRA_LEAD_ALERT_RECIPIENTS || "")
    .split(",")
    .map((address) => address.trim())
    .filter(Boolean);
  const body = [
    `Work email: ${lead.email}`,
    `Jira seats: ${lead.jira_seats}`,
    `Jira plan: ${lead.jira_plan}`,
    `Migration goal: ${lead.migration_goal}`,
    `Source: ${lead.utm_source}`,
    `Medium: ${lead.utm_medium || "—"}`,
    `Campaign: ${lead.utm_campaign || "—"}`,
    `Submitted: ${lead.submitted_at}`,
    `Lead ID: ${lead.id}`,
  ].join("\n");

  await Promise.all([...new Set(recipients)].map(async (to) => {
    try {
      await env.JIRA_LEAD_EMAIL.send({
        from: "lead-alerts@alerts.ticketterminal.dev",
        to,
        subject: "Ticket Terminal: new qualified Jira lead",
        text: body,
      });
    } catch {
      console.error("Jira lead alert delivery failed", { leadId: lead.id });
    }
  }));
}

async function jiraDemandLead(request, env, ctx) {
  if (!sameOriginRequest(request) || hasAutomatedUserAgent(request)) {
    return Response.json({ error: "Request rejected." }, { status: 403 });
  }
  if (!env.JIRA_DEMAND_LEADS) {
    return Response.json(
      { error: "Lead capture is temporarily unavailable." },
      { status: 503 },
    );
  }

  const contentLength = Number(request.headers.get("content-length") || 0);
  if (contentLength > 16_384) {
    return Response.json({ error: "Request is too large." }, { status: 413 });
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return Response.json({ error: "Invalid request." }, { status: 400 });
  }

  if (cleanText(body.website, 200)) {
    return Response.json({ accepted: true });
  }

  const startedAt = Number(body.started_at);
  const elapsed = Date.now() - startedAt;
  if (!Number.isFinite(startedAt) || elapsed < 2500 || elapsed > 86_400_000) {
    return Response.json({ error: "Please reload the form and try again." }, { status: 400 });
  }

  const email = cleanText(body.email, 254).toLowerCase();
  const jiraSeats = Number.parseInt(body.jira_seats, 10);
  const jiraPlan = cleanText(body.jira_plan, 32);
  const migrationGoal = cleanText(body.migration_goal, 48);
  const allowedPlans = new Set(["standard", "premium", "enterprise"]);
  const allowedGoals = new Set(["replace", "reduce", "bridge", "evaluate"]);

  if (!validEmail(email)) {
    return Response.json({ error: "Enter a valid work email." }, { status: 400 });
  }
  if (!Number.isInteger(jiraSeats) || jiraSeats < 11 || jiraSeats > 100_000) {
    return Response.json({ error: "Enter a Jira seat count of 11 or more." }, { status: 400 });
  }
  if (!allowedPlans.has(jiraPlan) || !allowedGoals.has(migrationGoal)) {
    return Response.json({ error: "Select a valid plan and migration goal." }, { status: 400 });
  }

  const submittedAt = new Date().toISOString();
  const id = crypto.randomUUID();
  const lead = {
    id,
    submitted_at: submittedAt,
    email,
    jira_seats: jiraSeats,
    jira_plan: jiraPlan,
    migration_goal: migrationGoal,
    utm_source: cleanText(body.utm_source, 80) || "direct",
    utm_medium: cleanText(body.utm_medium, 80),
    utm_campaign: cleanText(body.utm_campaign, 120),
    landing_path: cleanText(body.landing_path, 120),
    country: request.cf?.country || "unknown",
  };

  await env.JIRA_DEMAND_LEADS.put(
    `lead:${submittedAt}:${id}`,
    JSON.stringify(lead),
    { expirationTtl: LEAD_RETENTION_SECONDS },
  );

  if (env.JIRA_LEAD_EMAIL && env.JIRA_LEAD_ALERT_RECIPIENTS) {
    ctx.waitUntil(sendLeadAlerts(env, lead));
  }

  env.CAMPAIGN_CLICKS?.writeDataPoint({
    indexes: [new URL(request.url).hostname],
    blobs: [
      JIRA_DEMAND_CAMPAIGN,
      "qualified_lead",
      request.cf?.country || "unknown",
      lead.utm_source,
      id,
    ],
    doubles: [1, jiraSeats],
  });

  return Response.json(
    { accepted: true },
    { status: 201, headers: { "Cache-Control": "no-store, private" } },
  );
}

function redirectWithTracking(request, env, campaign) {
  const requestUrl = new URL(request.url);
  const existingVisitor = cookieValue(request.headers.get("cookie"), VISITOR_COOKIE);
  const visitorId = existingVisitor || crypto.randomUUID();

  if (!isAutomatedRequest(request)) {
    env.CAMPAIGN_CLICKS.writeDataPoint({
      indexes: [requestUrl.hostname],
      blobs: [
        CAMPAIGN_NAME,
        campaign.content,
        request.cf?.country || "unknown",
        referrerHost(request.headers.get("referer")),
        visitorId,
      ],
      doubles: [1],
    });
  }

  const headers = new Headers({
    Location: campaign.destination,
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "strict-origin-when-cross-origin",
  });

  if (!existingVisitor) {
    headers.append(
      "Set-Cookie",
      `${VISITOR_COOKIE}=${visitorId}; Max-Age=2592000; Path=/go/; Secure; HttpOnly; SameSite=Lax`,
    );
  }

  return new Response(null, { status: 302, headers });
}

function authorizedForStats(request, env) {
  const authorization = request.headers.get("authorization") || "";
  return Boolean(
    env.CAMPAIGN_STATS_TOKEN &&
      authorization === `Bearer ${env.CAMPAIGN_STATS_TOKEN}`,
  );
}

async function campaignStats(request, env) {
  if (!authorizedForStats(request, env)) {
    return Response.json(
      { error: "Unauthorized" },
      { status: 401, headers: { "Cache-Control": "no-store, private" } },
    );
  }

  try {
    const result = await env.ANALYTICS_SQL.query({
      query: `
        SELECT
          blob2 AS content,
          COUNT(*) AS clicks,
          COUNT(DISTINCT blob5) AS unique_visitors
        FROM events.analyticsEngine."ticket_terminal_campaign_clicks"
        WHERE timestamp >= NOW() - INTERVAL '30' DAY
          AND blob1 = $campaign
        GROUP BY content
        ORDER BY clicks DESC
      `,
      params: { campaign: CAMPAIGN_NAME },
    });

    return Response.json(
      {
        campaign: CAMPAIGN_NAME,
        window_days: 30,
        routes: result.data || [],
        privacy:
          "Aggregate first-party counts only. No names, emails, IP addresses, or fingerprinting are stored.",
      },
      { headers: { "Cache-Control": "no-store, private" } },
    );
  } catch (error) {
    return Response.json(
      {
        campaign: CAMPAIGN_NAME,
        window_days: 30,
        routes: [],
        pending: true,
        message: "Analytics are initializing. Check again after the first campaign click.",
      },
      { status: 202, headers: { "Cache-Control": "no-store, private" } },
    );
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = normalizePath(url.pathname);
    const campaign = CAMPAIGNS[path];

    if (campaign && (request.method === "GET" || request.method === "HEAD")) {
      return redirectWithTracking(request, env, campaign);
    }

    if (path === "/api/campaign-stats" && request.method === "GET") {
      return campaignStats(request, env);
    }

    if (path === "/api/jira-demand-leads" && request.method === "POST") {
      return jiraDemandLead(request, env, ctx);
    }

    return env.ASSETS.fetch(request);
  },
};
