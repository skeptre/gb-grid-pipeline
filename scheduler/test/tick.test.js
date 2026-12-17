import { test } from "node:test";
import assert from "node:assert/strict";
import { hourStartIso, tick } from "../src/index.js";
import worker from "../src/index.js";

const TOKEN = "ghp_SECRET_TOKEN_VALUE_123";
const env = {
  GITHUB_TOKEN: TOKEN,
  GITHUB_REPO: "skeptre/gb-grid-pipeline",
  WORKFLOW_FILE: "pipeline.yml",
  GIT_REF: "master",
};
const NOW = new Date("2026-12-15T05:53:00Z");

const json = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });

// Fake fetch: records calls; `get` and `post` are functions returning a Response (or throwing).
function fake({ get, post }) {
  const calls = [];
  const fn = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    if ((init.method ?? "GET") === "POST") return post();
    return get();
  };
  fn.calls = calls;
  return fn;
}

// Capture every console line during a test, so we can check no secret leaks.
function capture(t) {
  const lines = [];
  for (const m of ["log", "warn", "error", "info"]) {
    t.mock.method(console, m, (...a) => lines.push(a.map(String).join(" ")));
  }
  return lines;
}

const posts = (f) => f.calls.filter((c) => c.init.method === "POST");

test("hourStartIso: 05:53:59Z -> 05:00, 06:00:00Z -> 06:00", () => {
  assert.equal(hourStartIso(new Date("2026-12-15T05:53:59Z")), "2026-12-15T05:00:00Z");
  assert.equal(hourStartIso(new Date("2026-12-15T06:00:00Z")), "2026-12-15T06:00:00Z");
  assert.equal(hourStartIso(new Date("2026-12-15T05:59:59.999Z")), "2026-12-15T05:00:00Z");
});

test("a run exists this hour: no POST, logs skip", async (t) => {
  const lines = capture(t);
  const f = fake({ get: () => json({ total_count: 1, workflow_runs: [{}] }), post: () => new Response(null, { status: 204 }) });
  const out = await tick(env, NOW, f);
  assert.equal(posts(f).length, 0);
  assert.equal(out, "skip: 1 run(s) since 05:00Z");
  assert.ok(lines.includes("skip: 1 run(s) since 05:00Z"));
});

test("GET url: created=>= is URL-encoded and uses the hour start", async (t) => {
  capture(t);
  const f = fake({ get: () => json({ total_count: 1 }), post: () => new Response(null, { status: 204 }) });
  await tick(env, new Date("2026-12-15T05:53:59Z"), f);
  assert.equal(
    f.calls[0].url,
    "https://api.github.com/repos/skeptre/gb-grid-pipeline/actions/workflows/pipeline.yml/runs?created=%3E%3D2026-12-15T05%3A00%3A00Z&per_page=1",
  );
  await tick(env, new Date("2026-12-15T06:00:00Z"), f);
  assert.match(f.calls[1].url, /created=%3E%3D2026-12-15T06%3A00%3A00Z/);
});

test("no run this hour: POSTs dispatch with the right body and headers", async (t) => {
  const lines = capture(t);
  const f = fake({ get: () => json({ total_count: 0, workflow_runs: [] }), post: () => new Response(null, { status: 204 }) });
  const out = await tick(env, NOW, f);
  assert.equal(out, "dispatched");
  assert.equal(posts(f).length, 1);
  const p = posts(f)[0];
  assert.equal(p.url, "https://api.github.com/repos/skeptre/gb-grid-pipeline/actions/workflows/pipeline.yml/dispatches");
  assert.deepEqual(JSON.parse(p.init.body), { ref: "master" });
  assert.equal(p.init.headers.Authorization, `Bearer ${TOKEN}`);
  assert.equal(p.init.headers.Accept, "application/vnd.github+json");
  assert.equal(p.init.headers["X-GitHub-Api-Version"], "2022-11-28");
  assert.equal(p.init.headers["User-Agent"], "gb-grid-scheduler");
  assert.ok(lines.includes("dispatched"));
  // GET carries the same headers
  assert.equal(f.calls[0].init.headers.Authorization, `Bearer ${TOKEN}`);
});

test("GET returns 500: still POSTs and logs a warning", async (t) => {
  const lines = capture(t);
  const f = fake({ get: () => new Response("boom", { status: 500 }), post: () => new Response(null, { status: 204 }) });
  const out = await tick(env, NOW, f);
  assert.equal(out, "get-failed-dispatched");
  assert.equal(posts(f).length, 1);
  assert.ok(lines.some((l) => l.startsWith("warn:") && l.includes("500")));
});

test("GET throws (network error): still POSTs", async (t) => {
  capture(t);
  const f = fake({ get: () => { throw new TypeError("network down"); }, post: () => new Response(null, { status: 204 }) });
  const out = await tick(env, NOW, f);
  assert.equal(out, "get-failed-dispatched");
  assert.equal(posts(f).length, 1);
});

test("GET 200 with a body that is not JSON: still POSTs", async (t) => {
  capture(t);
  const f = fake({ get: () => new Response("<html>", { status: 200 }), post: () => new Response(null, { status: 204 }) });
  const out = await tick(env, NOW, f);
  assert.equal(out, "get-failed-dispatched");
  assert.equal(posts(f).length, 1);
});

for (const status of [401, 422]) {
  test(`POST ${status}: rejects with the status, no token in the message`, async (t) => {
    capture(t);
    const f = fake({
      get: () => json({ total_count: 0 }),
      post: () => new Response(`{"message":"nope"}`, { status }),
    });
    await assert.rejects(tick(env, NOW, f), (err) => {
      assert.ok(err.message.includes(String(status)));
      assert.ok(!err.message.includes(TOKEN));
      return true;
    });
  });
}

test("POST error body is truncated to 300 characters", async (t) => {
  capture(t);
  const f = fake({ get: () => json({ total_count: 0 }), post: () => new Response("x".repeat(5000), { status: 500 }) });
  await assert.rejects(tick(env, NOW, f, console.log, 0), (err) => {
    assert.ok(err.message.includes("500"));
    assert.ok(err.message.length < 400);
    return true;
  });
});

test("missing token: rejects before any fetch", async (t) => {
  capture(t);
  const f = fake({ get: () => json({ total_count: 0 }), post: () => new Response(null, { status: 204 }) });
  await assert.rejects(tick({ ...env, GITHUB_TOKEN: undefined }, NOW, f), /GITHUB_TOKEN/);
  await assert.rejects(tick({ ...env, GITHUB_TOKEN: "" }, NOW, f), /GITHUB_TOKEN/);
  assert.equal(f.calls.length, 0);
});

test("token never appears in any log line (all paths)", async (t) => {
  const lines = capture(t);
  const ok = () => new Response(null, { status: 204 });
  await tick(env, NOW, fake({ get: () => json({ total_count: 2 }), post: ok }));
  await tick(env, NOW, fake({ get: () => json({ total_count: 0 }), post: ok }));
  await tick(env, NOW, fake({ get: () => new Response("x", { status: 503 }), post: ok }));
  await tick(env, NOW, fake({ get: () => { throw new Error(`fail with ${TOKEN}`); }, post: ok }));
  await assert.rejects(tick(env, NOW, fake({ get: () => json({ total_count: 0 }), post: () => new Response("bad", { status: 401 }) })));
  assert.ok(lines.length >= 5);
  for (const l of lines) assert.ok(!l.includes(TOKEN), `token leaked in: ${l}`);
});

test("worker.scheduled uses controller.scheduledTime and fetch", async (t) => {
  capture(t);
  const f = fake({ get: () => json({ total_count: 1 }), post: () => new Response(null, { status: 204 }) });
  t.mock.method(globalThis, "fetch", f);
  await worker.scheduled({ scheduledTime: Date.parse("2026-12-15T06:53:00Z") }, env, {});
  assert.match(f.calls[0].url, /created=%3E%3D2026-12-15T06%3A00%3A00Z/);
});

// --- retry and success rules for the dispatch ---
const ok204 = () => new Response(null, { status: 204 });
const noRuns = () => json({ total_count: 0 });
// POST answers from a list, one per call; an Error in the list is thrown.
function postSeq(...answers) {
  let i = 0;
  return () => {
    const a = answers[Math.min(i++, answers.length - 1)];
    if (a instanceof Error) throw a;
    return a;
  };
}

test("POST network error then 204: retries once and resolves", async (t) => {
  const lines = capture(t);
  const f = fake({ get: noRuns, post: postSeq(new TypeError("reset"), ok204()) });
  const out = await tick(env, NOW, f, console.log, 0);
  assert.equal(out, "dispatched");
  assert.equal(posts(f).length, 2);
  assert.ok(lines.some((l) => l.startsWith("warn:") && l.includes("retrying")));
});

test("POST network error twice: rejects after exactly 2 POSTs", async (t) => {
  capture(t);
  const f = fake({ get: noRuns, post: postSeq(new TypeError("reset"), new TypeError("reset again")) });
  await assert.rejects(tick(env, NOW, f, console.log, 0), /reset again/);
  assert.equal(posts(f).length, 2);
});

test("POST 503 then 204: retries once and resolves", async (t) => {
  capture(t);
  const f = fake({ get: noRuns, post: postSeq(new Response("busy", { status: 503 }), ok204()) });
  const out = await tick(env, NOW, f, console.log, 0);
  assert.equal(out, "dispatched");
  assert.equal(posts(f).length, 2);
});

test("POST 503 twice: rejects with 503, exactly 2 POSTs", async (t) => {
  capture(t);
  const f = fake({ get: noRuns, post: postSeq(new Response("a", { status: 503 }), new Response("b", { status: 503 })) });
  await assert.rejects(tick(env, NOW, f, console.log, 0), /503/);
  assert.equal(posts(f).length, 2);
});

test("POST 401 and 422 are not retried", async (t) => {
  capture(t);
  for (const status of [401, 404, 422]) {
    const f = fake({ get: noRuns, post: () => new Response("no", { status }) });
    await assert.rejects(tick(env, NOW, f, console.log, 0), new RegExp(String(status)));
    assert.equal(posts(f).length, 1);
  }
});

test("the retry waits (default delay is about 5 s)", async (t) => {
  capture(t);
  const f = fake({ get: noRuns, post: postSeq(new Response("x", { status: 502 }), ok204()) });
  const start = Date.now();
  await tick(env, NOW, f, console.log, 30);
  assert.ok(Date.now() - start >= 25);
});

test("GET 200 with no total_count: dispatches with a warning", async (t) => {
  const lines = capture(t);
  const f = fake({ get: () => json({ workflow_runs: [] }), post: ok204 });
  const out = await tick(env, NOW, f, console.log, 0);
  assert.equal(out, "get-failed-dispatched");
  assert.equal(posts(f).length, 1);
  assert.ok(lines.some((l) => l.startsWith("warn:") && l.includes("total_count")));
});

test("a non-204 2xx dispatch answer (200 with run details) counts as success", async (t) => {
  capture(t);
  const f = fake({ get: noRuns, post: () => json({ workflow_run_id: 1, run_url: "x" }, 200) });
  const out = await tick(env, NOW, f, console.log, 0);
  assert.equal(out, "dispatched");
  assert.equal(posts(f).length, 1);
  assert.equal(JSON.parse(posts(f)[0].init.body).return_run_details, undefined);
});
