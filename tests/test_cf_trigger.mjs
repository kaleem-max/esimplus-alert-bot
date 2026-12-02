import assert from "node:assert/strict";
import test from "node:test";
import worker, {
  deriveNewestUS,
  redactSecrets,
  timingSafeEqualStrings,
} from "../cf-trigger/src/index.js";

const ENV = {
  GITHUB_PAT: "dummy_pat_secret_value",
  ADMIN_TOKEN: "0123456789abcdef0123456789abcdef",
  NTFY_TOPIC: "dummy-watchdog-topic-secret",
  GITHUB_OWNER: "example-owner",
  GITHUB_REPO: "esimplus-alert-bot",
  GITHUB_WORKFLOW: "monitor.yml",
  GITHUB_REF: "main",
  STATE_FILE_PATH: "state/seen.json",
  STALE_THRESHOLD_HOURS: "5",
};

function makeCtx() {
  const promises = [];
  return {
    waitUntil(p) { promises.push(p); },
    async flush() { await Promise.all(promises); },
  };
}

function assertSecurityHeaders(res) {
  assert.equal(res.headers.get("Cache-Control"), "no-store");
  assert.equal(res.headers.get("X-Content-Type-Options"), "nosniff");
  assert.equal(res.headers.get("X-Robots-Tag"), "noindex, nofollow");
  assert.equal(res.headers.get("Referrer-Policy"), "no-referrer");
}

const realFetch = globalThis.fetch;

test.afterEach(() => {
  globalThis.fetch = realFetch;
});

test("timingSafeEqualStrings matches equal and rejects unequal/different-length", async () => {
  assert.equal(await timingSafeEqualStrings("abc123", "abc123"), true);
  assert.equal(await timingSafeEqualStrings("abc123", "abc124"), false);
  assert.equal(await timingSafeEqualStrings("abc", "abc123"), false);
  assert.equal(await timingSafeEqualStrings("", "abc"), false);
});

test("redactSecrets masks GITHUB_PAT, ADMIN_TOKEN, and NTFY_TOPIC", () => {
  const leaked = `Failed auth ${ENV.GITHUB_PAT} bearer ${ENV.ADMIN_TOKEN} topic=${ENV.NTFY_TOPIC}`;
  const clean = redactSecrets(leaked, ENV);
  assert.ok(!clean.includes(ENV.GITHUB_PAT));
  assert.ok(!clean.includes(ENV.ADMIN_TOKEN));
  assert.ok(!clean.includes(ENV.NTFY_TOPIC));
  assert.equal(clean, "Failed auth [REDACTED] bearer [REDACTED] topic=[REDACTED]");
});

test("deriveNewestUS prefers explicit state fields and excludes PR/CA in fallback", () => {
  const explicit = deriveNewestUS({
    newestUS: "+1 478-887-0168",
    newestUSCreatedAt: "2026-12-02T04:03:04.000000Z",
    seen: { "19396090018": "2026-12-02T04:03:06.000000Z" },
  });
  assert.equal(explicit.newestUS, "+1 478-887-0168");

  const fallback = deriveNewestUS({
    seen: {
      "19396090018": "2026-12-02T04:03:06.000000Z",
      "14503283794": "2026-12-02T00:03:09.000000Z",
      "14788870168": "2026-12-02T04:03:04.000000Z",
    },
  });
  assert.equal(fallback.newestUS, "+1 478-887-0168");
});

test("GET /health returns clean JSON, security headers, and zero secrets", async () => {
  const recent = new Date(Date.now() - 20 * 60_000).toISOString();
  globalThis.fetch = async (url, init) => {
    assert.equal(init.headers["X-GitHub-Api-Version"], "2026-03-10");
    if (String(url).includes("/contents/state/seen.json")) {
      return new Response(JSON.stringify({
        seen: { "14788870168": "2026-12-02T04:03:04.000000Z" },
        newestUS: "+1 478-887-0168",
        newestUSCreatedAt: "2026-12-02T04:03:04.000000Z",
        consecutiveFailures: 0,
        lastSuccessAt: recent,
      }), { status: 200 });
    }
    return new Response(JSON.stringify({
      workflow_runs: [{
        id: 999,
        status: "completed",
        conclusion: "success",
        event: "workflow_dispatch",
        updated_at: recent,
        html_url: "https://github.com/example-owner/esimplus-alert-bot/actions/runs/999",
      }],
    }), { status: 200 });
  };
  const res = await worker.fetch(new Request("https://placeholder.example/health"), ENV);
  assert.equal(res.status, 200);
  assertSecurityHeaders(res);
  const text = await res.text();
  assert.ok(!text.includes(ENV.GITHUB_PAT));
  assert.ok(!text.includes(ENV.ADMIN_TOKEN));
  assert.ok(!text.includes(ENV.NTFY_TOPIC));
  const data = JSON.parse(text);
  assert.equal(data.ok, true);
  assert.equal(data.stale, false);
  assert.equal(data.newestUS, "+1 478-887-0168");
  assert.equal(data.seededCount, 1);
  assert.equal(data.lastWorkflowRun.id, 999);
});

test("POST /test-alert enforces Bearer auth, sets security headers, and sends return_run_details=true", async () => {
  const unauth = await worker.fetch(new Request("https://placeholder.example/test-alert", { method: "POST" }), ENV);
  assert.equal(unauth.status, 401);
  assertSecurityHeaders(unauth);

  let sentBody = null;
  globalThis.fetch = async (url, init) => {
    if (String(url).includes("/dispatches")) {
      sentBody = JSON.parse(init.body);
      return new Response(JSON.stringify({
        workflow_run_id: 424242,
        run_url: "https://api.github.com/repos/example-owner/esimplus-alert-bot/actions/runs/424242",
        html_url: "https://github.com/example-owner/esimplus-alert-bot/actions/runs/424242",
      }), { status: 200 });
    }
    throw new Error("Unexpected URL: " + url);
  };

  const authed = await worker.fetch(
    new Request("https://placeholder.example/test-alert", {
      method: "POST",
      headers: { Authorization: `Bearer ${ENV.ADMIN_TOKEN}` },
    }),
    ENV
  );
  assert.equal(authed.status, 200);
  assertSecurityHeaders(authed);
  const body = await authed.json();
  assert.equal(body.dispatched, true);
  assert.equal(body.workflow_run_id, 424242);
  assert.equal(sentBody.return_run_details, true);
  assert.equal(sentBody.inputs.mode, "single");
  assert.equal(sentBody.inputs.send_test_alert, "true");
});

test("scheduled drop-window skips dispatch if a workflow run is already in_progress", async () => {
  let dispatchCalled = false;
  globalThis.fetch = async (url) => {
    if (String(url).includes("/runs")) {
      return new Response(JSON.stringify({ workflow_runs: [{ id: 777, status: "in_progress", html_url: "https://gh/777" }] }), { status: 200 });
    }
    if (String(url).includes("/dispatches")) dispatchCalled = true;
    return new Response(null, { status: 204 });
  };
  const ctx = makeCtx();
  await worker.scheduled({ cron: "2 0,4,8,12,16,20 * * *", scheduledTime: Date.now() }, ENV, ctx);
  await ctx.flush();
  assert.equal(dispatchCalled, false);
});

test("off-hour cron fires Watchdog alert when state is >5h stale", async () => {
  const ntfyCalls = [];
  const staleIso = new Date(Date.now() - 6.2 * 3_600_000).toISOString();
  globalThis.fetch = async (url, init) => {
    if (String(url).startsWith("https://ntfy.sh/")) {
      ntfyCalls.push(JSON.parse(init.body));
      return new Response("{}", { status: 200 });
    }
    if (String(url).includes("/contents/state/seen.json")) {
      return new Response(JSON.stringify({ seen: {}, lastSuccessAt: staleIso, consecutiveFailures: 0 }), { status: 200 });
    }
    if (String(url).includes("/runs")) {
      return new Response(JSON.stringify({ workflow_runs: [{ id: 1, status: "completed", conclusion: "success" }] }), { status: 200 });
    }
    if (String(url).includes("/dispatches")) {
      return new Response(null, { status: 204 });
    }
    throw new Error("Unexpected URL: " + url);
  };
  const ctx = makeCtx();
  await worker.scheduled({ cron: "25 2,6,10,14,18,22 * * *", scheduledTime: Date.now() }, ENV, ctx);
  await ctx.flush();
  assert.equal(ntfyCalls.length, 1);
  assert.equal(ntfyCalls[0].title, "eSIM Bot Watchdog: Runner Stale/Failing");
  assert.equal(ntfyCalls[0].priority, 4);
});

test("dispatch failure retries once, fires redacted ntfy alert, and returns sanitized 502", async () => {
  const ntfyCalls = [];
  let dispatchAttempts = 0;
  globalThis.fetch = async (url, init) => {
    if (String(url).startsWith("https://ntfy.sh/")) {
      ntfyCalls.push(JSON.parse(init.body));
      return new Response("{}", { status: 200 });
    }
    if (String(url).includes("/dispatches")) {
      dispatchAttempts++;
      return new Response(`{"message":"Bad credentials ${ENV.GITHUB_PAT}"}`, { status: 401 });
    }
    throw new Error("Unexpected URL: " + url);
  };
  const res = await worker.fetch(
    new Request("https://placeholder.example/test-alert", {
      method: "POST",
      headers: { Authorization: `Bearer ${ENV.ADMIN_TOKEN}` },
    }),
    ENV
  );
  assert.equal(res.status, 502);
  assertSecurityHeaders(res);
  const body = await res.json();
  assert.equal(body.error, "upstream_dispatch_failed");
  assert.ok(!JSON.stringify(body).includes(ENV.GITHUB_PAT));
  assert.equal(dispatchAttempts, 2);
  assert.equal(ntfyCalls.length, 1);
  assert.equal(ntfyCalls[0].title, "eSIM Trigger Failed: HTTP 401");
  assert.ok(!ntfyCalls[0].message.includes(ENV.GITHUB_PAT));
  assert.ok(ntfyCalls[0].message.includes("[REDACTED]"));
});

test("unknown route returns 404 with security headers", async () => {
  const res = await worker.fetch(new Request("https://placeholder.example/unknown"), ENV);
  assert.equal(res.status, 404);
  assertSecurityHeaders(res);
});
