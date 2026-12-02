/**
 * Zero-Jitter Cloudflare Scheduler, Dead-Man's-Switch & /health Worker
 *
 * Talks ONLY to api.github.com and ntfy.sh (NEVER to esimplus.me).
 * Zero npm runtime dependencies — pure standard ES Module JavaScript.
 *
 * Secrets (set via `wrangler secret put`):
 *   - GITHUB_PAT   (Fine-grained PAT scoped to single repo: Actions R/W, Contents R/O)
 *   - ADMIN_TOKEN  (Random 32-byte hex Bearer token for /test-alert and /trigger)
 *   - NTFY_TOPIC   (Private ntfy.sh topic for watchdog & dispatch-failure alerts only)
 */

const GITHUB_API_BASE = "https://api.github.com";
const GITHUB_API_VERSION = "2026-03-10";
const WORKER_USER_AGENT = "esim-trigger-worker/1.0";
const NTFY_ENDPOINT = "https://ntfy.sh/";

const DROP_WINDOW_CRON = "2 0,4,8,12,16,20 * * *";

// Fallback NANP non-US area codes (PR + common CA) used ONLY if state.newestUS is absent
const NON_US_NANP_PREFIXES = new Set([
  "1787", "1939",
  "1204", "1226", "1236", "1249", "1250", "1263", "1289", "1306", "1343",
  "1354", "1365", "1367", "1368", "1382", "1403", "1416", "1418", "1431",
  "1437", "1438", "1450", "1468", "1474", "1506", "1514", "1519", "1548",
  "1579", "1581", "1584", "1587", "1604", "1613", "1639", "1647", "1672",
  "1683", "1705", "1709", "1742", "1753", "1778", "1780", "1782", "1807",
  "1819", "1825", "1867", "1873", "1902", "1905",
]);

export function redactSecrets(text, env = {}) {
  let out = String(text ?? "");
  const secrets = [env?.NTFY_TOPIC, env?.GITHUB_PAT, env?.ADMIN_TOKEN];
  for (const secret of secrets) {
    if (typeof secret === "string" && secret.trim().length > 0) {
      out = out.split(secret.trim()).join("[REDACTED]");
    }
  }
  return out;
}

function logJson(level, event, details = {}) {
  const entry = {
    ts: new Date().toISOString(),
    level,
    event,
    ...details,
  };
  if (level === "error") {
    console.error(JSON.stringify(entry));
  } else {
    console.log(JSON.stringify(entry));
  }
}

function getRepoConfig(env) {
  const owner = env.GITHUB_OWNER;
  if (!owner) {
    throw new Error("Missing required GITHUB_OWNER env/secret");
  }
  const repo = env.GITHUB_REPO || "esimplus-alert-bot";
  const workflow = env.GITHUB_WORKFLOW || "monitor.yml";
  const ref = env.GITHUB_REF || "main";
  const statePath = env.STATE_FILE_PATH || "state/seen.json";
  const staleThresholdHours = Number(env.STALE_THRESHOLD_HOURS || 5);
  return {
    owner,
    repo,
    workflow,
    ref,
    statePath,
    staleThresholdHours: Number.isFinite(staleThresholdHours) ? staleThresholdHours : 5,
    actionsUrl: `https://github.com/${owner}/${repo}/actions`,
  };
}

function githubHeaders(env, accept = "application/vnd.github+json") {
  return {
    Authorization: `Bearer ${env.GITHUB_PAT}`,
    Accept: accept,
    "X-GitHub-Api-Version": GITHUB_API_VERSION,
    "User-Agent": WORKER_USER_AGENT,
  };
}

function jsonResponse(data, status = 200) {
  return new Response(JSON.stringify(data, null, 2), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "X-Robots-Tag": "noindex, nofollow",
      "Referrer-Policy": "no-referrer",
    },
  });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function sanitizeTopic(raw) {
  return String(raw || "").trim().replace(/[^A-Za-z0-9_-]/g, "");
}

function formatNanpPhone(digits) {
  if (/^1\d{10}$/.test(digits)) {
    return `+1 ${digits.slice(1, 4)}-${digits.slice(4, 7)}-${digits.slice(7)}`;
  }
  return `+${digits}`;
}

export function deriveNewestUS(state) {
  if (state && typeof state.newestUS === "string" && state.newestUS.trim()) {
    return {
      newestUS: state.newestUS.trim(),
      newestUSCreatedAt: state.newestUSCreatedAt || null,
    };
  }
  const seen = state && state.seen && typeof state.seen === "object" ? state.seen : {};
  let bestPhone = null;
  let bestCreatedAt = null;
  for (const [phone, createdAt] of Object.entries(seen)) {
    if (!/^1\d{10}$/.test(phone)) continue;
    if (NON_US_NANP_PREFIXES.has(phone.slice(0, 4))) continue;
    if (typeof createdAt !== "string") continue;
    if (!bestCreatedAt || createdAt > bestCreatedAt) {
      bestCreatedAt = createdAt;
      bestPhone = phone;
    }
  }
  return {
    newestUS: bestPhone ? formatNanpPhone(bestPhone) : null,
    newestUSCreatedAt: bestCreatedAt,
  };
}

export async function timingSafeEqualStrings(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) {
    return false;
  }
  const enc = new TextEncoder();
  const [hashA, hashB] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const bufA = new Uint8Array(hashA);
  const bufB = new Uint8Array(hashB);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(bufA, bufB);
  }
  let diff = 0;
  for (let i = 0; i < bufA.length; i++) {
    diff |= bufA[i] ^ bufB[i];
  }
  return diff === 0;
}

async function verifyAdminBearer(request, env) {
  if (!env.ADMIN_TOKEN) return false;
  const authHeader = request.headers.get("Authorization") || "";
  if (!authHeader.startsWith("Bearer ")) return false;
  const token = authHeader.slice(7).trim();
  if (!token) return false;
  return timingSafeEqualStrings(token, env.ADMIN_TOKEN);
}

async function sendNtfyAlert(env, { title, message, priority = 4, tags = ["warning"], click }) {
  const topic = sanitizeTopic(env.NTFY_TOPIC);
  if (!topic) {
    logJson("error", "ntfy_skipped_missing_topic", { title });
    return { ok: false, status: 0 };
  }
  const payload = {
    topic,
    title,
    message,
    priority,
    tags,
  };
  if (click) payload.click = click;

  try {
    const res = await fetch(NTFY_ENDPOINT, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "User-Agent": WORKER_USER_AGENT,
      },
      body: JSON.stringify(payload),
    });
    const ok = res.ok;
    logJson(ok ? "info" : "error", "ntfy_sent", {
      status: res.status,
      priority,
      title,
    });
    return { ok, status: res.status };
  } catch (err) {
    logJson("error", "ntfy_network_error", {
      title,
      error: redactSecrets(err instanceof Error ? err.message : String(err), env),
    });
    return { ok: false, status: 0 };
  }
}

async function fetchWorkflowRuns(env, perPage = 5) {
  const cfg = getRepoConfig(env);
  const url = `${GITHUB_API_BASE}/repos/${cfg.owner}/${cfg.repo}/actions/workflows/${cfg.workflow}/runs?per_page=${perPage}`;
  const res = await fetch(url, { headers: githubHeaders(env) });
  if (!res.ok) {
    const errText = redactSecrets((await res.text()).slice(0, 200), env);
    return { ok: false, status: res.status, runs: [], error: errText };
  }
  const data = await res.json();
  return {
    ok: true,
    status: res.status,
    runs: Array.isArray(data.workflow_runs) ? data.workflow_runs : [],
    error: null,
  };
}

async function fetchStateFile(env) {
  const cfg = getRepoConfig(env);
  const url = `${GITHUB_API_BASE}/repos/${cfg.owner}/${cfg.repo}/contents/${cfg.statePath}?ref=${encodeURIComponent(cfg.ref)}`;
  const res = await fetch(url, {
    headers: githubHeaders(env, "application/vnd.github.raw+json"),
  });
  if (!res.ok) {
    const errText = redactSecrets((await res.text()).slice(0, 200), env);
    return { ok: false, status: res.status, state: null, error: errText };
  }
  const state = await res.json();
  return { ok: true, status: res.status, state, error: null };
}

function summarizeRun(run) {
  if (!run) return null;
  return {
    id: run.id,
    status: run.status,
    conclusion: run.conclusion,
    event: run.event,
    updatedAt: run.updated_at,
    url: run.html_url,
  };
}

function computeHoursSince(isoTimestamp, nowMs = Date.now()) {
  if (!isoTimestamp || typeof isoTimestamp !== "string") return null;
  const parsed = Date.parse(isoTimestamp);
  if (Number.isNaN(parsed)) return null;
  const hours = Math.max(0, (nowMs - parsed) / 3_600_000);
  return Math.round(hours * 100) / 100;
}

async function dispatchWorkflow(env, { mode = "single", sendTestAlert = false, checkRunning = true, source = "manual" }) {
  const cfg = getRepoConfig(env);

  if (checkRunning) {
    const runsRes = await fetchWorkflowRuns(env, 5);
    if (runsRes.ok) {
      const active = runsRes.runs.find((r) => r.status === "in_progress" || r.status === "queued");
      if (active) {
        logJson("info", "dispatch_skipped", {
          skipped: true,
          reason: "already_running",
          runId: active.id,
          status: active.status,
          source,
          mode,
        });
        return {
          ok: true,
          skipped: true,
          reason: "already_running",
          runId: active.id,
          html_url: active.html_url,
        };
      }
    } else {
      logJson("error", "runs_precheck_failed", { status: runsRes.status, source });
    }
  }

  const url = `${GITHUB_API_BASE}/repos/${cfg.owner}/${cfg.repo}/actions/workflows/${cfg.workflow}/dispatches`;
  const body = JSON.stringify({
    ref: cfg.ref,
    inputs: {
      mode,
      send_test_alert: sendTestAlert ? "true" : "false",
    },
    return_run_details: true,
  });

  let lastStatus = 0;
  let lastErrBody = "";

  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: {
          ...githubHeaders(env),
          "Content-Type": "application/json",
        },
        body,
      });
      lastStatus = res.status;

      if (res.status === 200 || res.status === 204) {
        let details = {};
        if (res.status === 200) {
          try {
            details = await res.json();
          } catch {
            details = {};
          }
        }
        const workflowRunId = details.workflow_run_id ?? null;
        const runUrl = details.run_url ?? null;
        const htmlUrl = details.html_url ?? cfg.actionsUrl;

        logJson("info", "workflow_dispatched", {
          status: res.status,
          source,
          mode,
          sendTestAlert,
          workflow_run_id: workflowRunId,
          html_url: htmlUrl,
        });

        return {
          ok: true,
          dispatched: true,
          status: res.status,
          workflow_run_id: workflowRunId,
          run_url: runUrl,
          html_url: htmlUrl,
        };
      }

      lastErrBody = redactSecrets((await res.text()).replace(/\s+/g, " ").slice(0, 200), env);
      logJson("error", "dispatch_attempt_failed", {
        attempt,
        status: res.status,
        source,
        mode,
        error: lastErrBody,
      });
    } catch (err) {
      lastStatus = 0;
      lastErrBody = redactSecrets(err instanceof Error ? err.message : String(err), env);
      logJson("error", "dispatch_network_error", { attempt, source, mode, error: lastErrBody });
    }

    if (attempt < 2) {
      await sleep(2000);
    }
  }

  // Dispatch failed after retry — immediately notify via ntfy.sh so outages are never silent
  await sendNtfyAlert(env, {
    title: `eSIM Trigger Failed: HTTP ${lastStatus || "NET"}`,
    message:
      `Cloudflare scheduler could not dispatch monitor.yml (${mode}, source=${source}).\n` +
      `HTTP Status: ${lastStatus}\n` +
      `Details: ${lastErrBody || "No response body"}`,
    priority: 4,
    tags: ["warning", "x"],
    click: cfg.actionsUrl,
  });

  return {
    ok: false,
    dispatched: false,
    status: lastStatus,
    error: lastErrBody,
  };
}

async function runDeadMansSwitch(env) {
  const cfg = getRepoConfig(env);
  const [stateRes, runsRes] = await Promise.all([
    fetchStateFile(env),
    fetchWorkflowRuns(env, 5),
  ]);

  const reasons = [];

  let hoursSinceLastSuccess = null;
  if (!stateRes.ok || !stateRes.state) {
    reasons.push(`Cannot read ${cfg.statePath} (HTTP ${stateRes.status})`);
  } else {
    hoursSinceLastSuccess = computeHoursSince(stateRes.state.lastSuccessAt);
    if (hoursSinceLastSuccess === null) {
      reasons.push("state.lastSuccessAt is missing/invalid");
    } else if (hoursSinceLastSuccess > cfg.staleThresholdHours) {
      reasons.push(`lastSuccessAt is ${hoursSinceLastSuccess}h old (threshold: ${cfg.staleThresholdHours}h)`);
    }
  }

  let recentConclusions = [];
  if (!runsRes.ok) {
    reasons.push(`Cannot list workflow runs (HTTP ${runsRes.status})`);
  } else {
    const completed = runsRes.runs.filter((r) => r.status === "completed");
    recentConclusions = completed.slice(0, 2).map((r) => `${r.id}:${r.conclusion}`);
    if (
      completed.length >= 2 &&
      completed.slice(0, 2).every((r) => r.conclusion === "failure" || r.conclusion === "cancelled")
    ) {
      reasons.push(`Last 2 completed runs failed/cancelled (${recentConclusions.join(", ")})`);
    }
  }

  if (reasons.length > 0) {
    logJson("error", "watchdog_triggered", {
      reasons,
      hoursSinceLastSuccess,
      recentConclusions,
    });
    await sendNtfyAlert(env, {
      title: "eSIM Bot Watchdog: Runner Stale/Failing",
      message:
        `Watchdog detected an issue with esimplus-alert-bot:\n` +
        reasons.map((r) => `- ${r}`).join("\n") +
        `\nChecked at: ${new Date().toISOString()}`,
      priority: 4,
      tags: ["warning", "rotating_light"],
      click: cfg.actionsUrl,
    });
    return { alerted: true, reasons };
  }

  logJson("info", "watchdog_ok", {
    hoursSinceLastSuccess,
    recentConclusions,
  });
  return { alerted: false, hoursSinceLastSuccess };
}

async function handleHealth(env) {
  const cfg = getRepoConfig(env);
  const [stateRes, runsRes] = await Promise.all([
    fetchStateFile(env),
    fetchWorkflowRuns(env, 2),
  ]);

  if (!stateRes.ok || !stateRes.state) {
    return jsonResponse(
      {
        ok: false,
        error: "upstream_state_unavailable",
        githubStatus: stateRes.status,
      },
      502
    );
  }

  const state = stateRes.state;
  const seen = state.seen && typeof state.seen === "object" ? state.seen : {};
  const hoursSinceLastSuccess = computeHoursSince(state.lastSuccessAt);
  const stale = hoursSinceLastSuccess === null || hoursSinceLastSuccess > cfg.staleThresholdHours;
  const { newestUS, newestUSCreatedAt } = deriveNewestUS(state);
  const lastRun = runsRes.ok && runsRes.runs.length > 0 ? summarizeRun(runsRes.runs[0]) : null;
  const consecutiveFailures = Number(state.consecutiveFailures || 0);

  const lastRunFailed =
    lastRun && lastRun.status === "completed" && (lastRun.conclusion === "failure" || lastRun.conclusion === "cancelled");

  const ok = !stale && consecutiveFailures < 5 && !lastRunFailed;

  return jsonResponse({
    ok,
    stale,
    newestUS,
    newestUSCreatedAt,
    seededCount: Object.keys(seen).length,
    lastSuccessAt: state.lastSuccessAt || null,
    hoursSinceLastSuccess,
    consecutiveFailures,
    lastWorkflowRun: lastRun,
  });
}

async function parseTriggerOptions(request) {
  const url = new URL(request.url);
  let mode = url.searchParams.get("mode") || "";
  let force = url.searchParams.get("force") === "true";

  if (!mode && (request.headers.get("Content-Type") || "").includes("application/json")) {
    try {
      const body = await request.json();
      if (body && typeof body.mode === "string") mode = body.mode;
      if (body && body.force === true) force = true;
    } catch {
      // Ignore empty/invalid JSON body and fall back to default mode
    }
  }

  if (mode !== "drop-window") mode = "single";
  return { mode, force };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const { pathname } = url;

    if (request.method === "GET" && pathname === "/health") {
      return handleHealth(env);
    }

    if (request.method === "POST" && pathname === "/test-alert") {
      const authed = await verifyAdminBearer(request, env);
      if (!authed) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      const res = await dispatchWorkflow(env, {
        mode: "single",
        sendTestAlert: true,
        checkRunning: false,
        source: "http_test_alert",
      });
      if (!res.ok) {
        return jsonResponse({ dispatched: false, status: res.status, error: "upstream_dispatch_failed" }, 502);
      }
      return jsonResponse({
        dispatched: true,
        workflow_run_id: res.workflow_run_id,
        run_url: res.run_url,
        html_url: res.html_url,
      });
    }

    if (request.method === "POST" && pathname === "/trigger") {
      const authed = await verifyAdminBearer(request, env);
      if (!authed) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      const { mode, force } = await parseTriggerOptions(request);
      const res = await dispatchWorkflow(env, {
        mode,
        sendTestAlert: false,
        checkRunning: !force,
        source: "http_trigger",
      });
      if (!res.ok) {
        return jsonResponse({ dispatched: false, status: res.status, error: "upstream_dispatch_failed" }, 502);
      }
      return jsonResponse(res);
    }

    return jsonResponse({ error: "not_found" }, 404);
  },

  async scheduled(controller, env, ctx) {
    const cron = controller.cron || "";
    logJson("info", "cron_fired", { cron, scheduledTime: controller.scheduledTime });

    const work = (async () => {
      if (cron === DROP_WINDOW_CRON) {
        await dispatchWorkflow(env, {
          mode: "drop-window",
          sendTestAlert: false,
          checkRunning: true,
          source: "cron_drop_window",
        });
      } else {
        await runDeadMansSwitch(env);
        await dispatchWorkflow(env, {
          mode: "single",
          sendTestAlert: false,
          checkRunning: true,
          source: "cron_off_hour_sweep",
        });
      }
    })();

    ctx.waitUntil(work);
    await work;
  },
};
