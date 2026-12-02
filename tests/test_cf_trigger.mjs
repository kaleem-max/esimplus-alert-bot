import assert from "node:assert/strict";
import worker, { deriveNewestUS, timingSafeEqualStrings } from "../cf-trigger/src/index.js";

const ENV = {
  GITHUB_PAT: "dummy_pat_value",
  ADMIN_TOKEN: "0123456789abcdef0123456789abcdef",
  NTFY_TOPIC: "dummy-watchdog-topic",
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

let passed = 0;

async function test(name, fn) {
  await fn();
  console.log("PASS:", name);
  passed++;
}

// 1. Constant-time string comparison
await test("timingSafeEqualStrings matches equal and rejects unequal/different-length", async () => {
  assert.equal(await timingSafeEqualStrings("abc123", "abc123"), true);
  assert.equal(await timingSafeEqualStrings("abc123", "abc124"), false);
  assert.equal(await timingSafeEqualStrings("abc", "abc123"), false);
  assert.equal(await timingSafeEqualStrings("", "abc"), false);
});

// 2. deriveNewestUS prefers explicit fields & falls back safely excluding PR/CA
await test("deriveNewestUS prefers explicit state fields and excludes PR/CA in fallback", async () => {
  const explicit = deriveNewestUS({
    newestUS: "+1 478-887-0168",
    newestUSCreatedAt: "2026-12-02T04:03:04.000000Z",
    seen: { "19396090018": "2026-12-02T04:03:06.000000Z" },
  });
  assert.equal(explicit.newestUS, "+1 478-887-0168");

  const fallback = deriveNewestUS({
    seen: {
      "19396090018": "2026-12-02T04:03:06.000000Z", // PR
      "14503283794": "2026-12-02T00:03:09.000000Z", // CA
      "14788870168": "2026-12-02T04:03:04.000000Z", // US
    },
  });
  assert.equal(fallback.newestUS, "+1 478-887-0168");
});

const realFetch = globalThis.fetch;

// 3. GET /health returns expected JSON without leaking secrets
await test("GET /health returns clean JSON and leaks zero secrets", async () => {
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
  const res = await worker.fetch(new Request("https://example.workers.dev/health"), ENV);
  assert.equal(res.status, 200);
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

// 4. POST /test-alert rejects missing/wrong token with 401 and dispatches with 200
await test("POST /test-alert enforces Bearer auth and sends return_run_details=true", async () => {
  const unauth = await worker.fetch(new Request("https://example.workers.dev/test-alert", { method: "POST" }), ENV);
  assert.equal(unauth.status, 401);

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
    new Request("https://example.workers.dev/test-alert", {
      method: "POST",
      headers: { Authorization: `Bearer ${ENV.ADMIN_TOKEN}` },
    }),
    ENV
  );
  assert.equal(authed.status, 200);
  const body = await authed.json();
  assert.equal(body.dispatched, true);
  assert.equal(body.workflow_run_id, 424242);
  assert.equal(sentBody.return_run_details, true);
  assert.equal(sentBody.inputs.mode, "single");
  assert.equal(sentBody.inputs.send_test_alert, "true");
});

// 5. Duplicate-run guard skips dispatch when a run is in_progress
await test("scheduled drop-window skips dispatch if a workflow run is already in_progress", async () => {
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

// 6. Dead-Man's-Switch alerts via ntfy.sh when lastSuccessAt > 5h old
await test("off-hour cron fires Watchdog alert when state is >5h stale", async () => {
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

// 7. Dispatch failure retries once and fires ntfy.sh self-alert
await test("dispatch failure retries once and fires ntfy.sh failure alert", async () => {
  const ntfyCalls = [];
  let dispatchAttempts = 0;
  globalThis.fetch = async (url, init) => {
    if (String(url).startsWith("https://ntfy.sh/")) {
      ntfyCalls.push(JSON.parse(init.body));
      return new Response("{}", { status: 200 });
    }
    if (String(url).includes("/dispatches")) {
      dispatchAttempts++;
      return new Response('{"message":"Bad credentials"}', { status: 401 });
    }
    throw new Error("Unexpected URL: " + url);
  };
  const res = await worker.fetch(
    new Request("https://example.workers.dev/test-alert", {
      method: "POST",
      headers: { Authorization: `Bearer ${ENV.ADMIN_TOKEN}` },
    }),
    ENV
  );
  assert.equal(res.status, 502);
  assert.equal(dispatchAttempts, 2);
  assert.equal(ntfyCalls.length, 1);
  assert.equal(ntfyCalls[0].title, "eSIM Trigger Failed: HTTP 401");
});

// 8. Unknown route returns 404
await test("unknown route returns 404", async () => {
  const res = await worker.fetch(new Request("https://example.workers.dev/unknown"), ENV);
  assert.equal(res.status, 404);
});

globalThis.fetch = realFetch;
console.log(`\nAll ${passed} Worker tests passed!`);
