// Starts the gb-grid-pipeline workflow when GitHub's own schedule has not.
// Runs on a Cloudflare cron trigger at minute 53 (UTC). Cloudflare runtime only: uses fetch, no Node APIs.

const API = "https://api.github.com";

/** Start of the UTC hour of `date`, as "YYYY-MM-DDTHH:00:00Z". */
export function hourStartIso(date) {
  return date.toISOString().slice(0, 13) + ":00:00Z";
}

function headers(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "gb-grid-scheduler",
  };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function snippet(text) {
  return String(text ?? "").slice(0, 300);
}

/**
 * One tick. Returns the decision string. Throws if the dispatch fails or the token is missing.
 * `fetchFn` is injectable for tests. `log` receives one line per decision.
 */
export async function tick(env, now = new Date(), fetchFn = fetch, log = console.log, retryDelayMs = 5000) {
  const token = env?.GITHUB_TOKEN;
  if (!token) {
    throw new Error("GITHUB_TOKEN secret is not set. Run: npx wrangler secret put GITHUB_TOKEN");
  }
  const base = `${API}/repos/${env.GITHUB_REPO}/actions/workflows/${env.WORKFLOW_FILE}`;
  const hour = hourStartIso(now);
  const hhmm = hour.slice(11, 16);

  // 1. Has any run been created this UTC hour? (any event, any status)
  let runs = null;
  try {
    const url = `${base}/runs?created=${encodeURIComponent(">=" + hour)}&per_page=1`;
    const res = await fetchFn(url, { headers: headers(token) });
    if (res.ok) {
      const body = await res.json();
      if (typeof body?.total_count === "number") runs = body.total_count;
      else console.warn("warn: runs response had no total_count");
    } else {
      console.warn(`warn: GET runs returned ${res.status}; dispatching anyway`);
    }
  } catch (err) {
    console.warn(`warn: GET runs failed (${err?.name ?? "Error"}); dispatching anyway`);
  }

  if (runs !== null && runs > 0) {
    const line = `skip: ${runs} run(s) since ${hhmm}Z`;
    log(line);
    return line;
  }

  // 2. Nothing this hour (or we could not tell): start the workflow.
  // One retry after a short wait on a network error or a 5xx answer.
  const dispatch = () =>
    fetchFn(`${base}/dispatches`, {
      method: "POST",
      headers: { ...headers(token), "Content-Type": "application/json" },
      body: JSON.stringify({ ref: env.GIT_REF }),
    });
  let res = null;
  try {
    res = await dispatch();
  } catch (err) {
    console.warn(`warn: POST dispatch failed (${err?.name ?? "Error"}); retrying once`);
  }
  if (res === null || res.status >= 500) {
    if (res) console.warn(`warn: POST dispatch returned ${res.status}; retrying once`);
    await sleep(retryDelayMs);
    res = await dispatch(); // a network error on the retry is thrown as is
  }
  if (!res.ok) {
    let text = "";
    try {
      text = snippet(await res.text());
    } catch {
      // ignore: body is only for the log
    }
    throw new Error(`dispatch failed: HTTP ${res.status} ${text}`.trim());
  }
  const line = runs === null ? "get-failed-dispatched" : "dispatched";
  log(line);
  return line;
}

export default {
  async scheduled(controller, env, ctx) {
    await tick(env, new Date(controller.scheduledTime));
  },
};
