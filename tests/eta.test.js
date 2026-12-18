// Tests for the progress bars' time-remaining estimate.
//
// The three functions under test are pure, so they are lifted straight out of
// app.js and run here rather than reimplemented -- a copy would pass happily
// while the real thing was broken.  Run by tests/test_ui.py under pytest, or
// directly with `node tests/eta.test.js`.
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(
  path.join(__dirname, "..", "ui", "static", "app.js"), "utf8");

// The estimator is one contiguous block; take it verbatim.
const from = src.indexOf("const ETA_WINDOW");
const to = src.indexOf("function follow(");
if (from < 0 || to < 0 || to <= from) {
  throw new Error("could not find the eta block in app.js");
}
const { trackProgress, etaSeconds, fmtEta, ETA_WINDOW } =
  new Function(src.slice(from, to)
    + "return { trackProgress, etaSeconds, fmtEta, ETA_WINDOW };")();

let failures = 0;
function check(name, cond) {
  if (!cond) { failures++; console.error("FAIL " + name); }
}
const eq = (name, got, want) =>
  check(`${name} (got ${JSON.stringify(got)}, want ${JSON.stringify(want)})`,
        got === want);

/** Feed a phase at a steady rate and return the final progress state. */
function feed(desc, total, perSec, seconds, t0 = 1000000, prev = null) {
  let p = prev || { desc: null, done: 0, total: 0, samples: [] };
  for (let s = 0; s <= seconds; s += 0.25) {
    p = trackProgress(p, desc, Math.round(perSec * s), total, t0 + s * 1000);
  }
  return p;
}

// -- nothing is claimed before there is anything to claim it from ----------
eq("no samples", etaSeconds({ total: 100, samples: [] }), null);
eq("one sample", etaSeconds({ total: 100, samples: [{ t: 0, done: 1 }] }), null);
eq("no total", etaSeconds({ total: 0, samples: [{t:0,done:1},{t:9e3,done:5}] }), null);
eq("span too short",
   etaSeconds({ total: 100, samples: [{t:0,done:0},{t:500,done:10}] }), null);
eq("stalled: no progress in the window",
   etaSeconds({ total: 100, samples: [{t:0,done:7},{t:20000,done:7}] }), null);

// -- a steady phase is estimated accurately --------------------------------
{
  // 10 files/s, 1000 to do, 20s elapsed -> 200 done, 800 left, 80s remaining.
  const p = feed("classify", 1000, 10, 20);
  const eta = etaSeconds(p);
  check(`steady rate (got ${eta})`, Math.abs(eta - 80) < 1.5);
  eq("done counts up", p.done, 200);
}

// -- the window forgets an old rate ----------------------------------------
{
  // 60s crawling at 1/s, then 30s sprinting at 50/s.  An average since t=0
  // would still be quoting something near the crawl; the window must not.
  let p = feed("classify", 10000, 1, 60);
  const t0 = 1000000 + 60000;
  for (let s = 0.25; s <= 30; s += 0.25) {
    p = trackProgress(p, "classify", 60 + Math.round(50 * s), 10000, t0 + s * 1000);
  }
  const eta = etaSeconds(p);              // ~8440 left at ~50/s -> ~169s
  check(`window forgets the slow start (got ${eta})`, eta > 100 && eta < 250);
  check("window is bounded",
        p.samples[p.samples.length - 1].t - p.samples[0].t <= ETA_WINDOW + 1000);
}

// -- a new phase starts a new countdown ------------------------------------
{
  const slow = feed("apply plan", 1000, 2, 30);
  const next = trackProgress(slow, "classify", 0, 500, 1000000 + 31000);
  eq("phase change drops the old samples", next.samples.length, 1);
  eq("and says nothing until it has a rate", etaSeconds(next), null);
}

// -- a counter that restarts under the same label is not read as negative --
{
  const p = feed("classify", 1000, 10, 20);
  const restarted = trackProgress(p, "classify", 0, 1000, 1000000 + 21000);
  eq("a restart drops the old samples", restarted.samples.length, 1);
  eq("and quotes nothing yet", etaSeconds(restarted), null);
}

// -- a phase that reports bytes is estimated from bytes ---------------------
{
  // A copy at a steady 10 MB/s: 99 small files fly past in the first second,
  // then one 1 GB movie takes the rest.  Counted in files this reads "99% done,
  // a moment left" for a minute and a half; counted in bytes it is a straight
  // line the whole way.
  const MB = 1e6, total = 100, workTotal = 1000 * MB;
  let p = { desc: null, done: 0, total: 0, samples: [] };
  let worst = 0;
  for (let s = 0; s <= 60; s += 0.25) {
    const work = 10 * MB * s;
    const done = Math.min(99, Math.round(s * 99));
    p = trackProgress(p, "copy", done, total, 1000000 + s * 1000, work, workTotal);
    const eta = etaSeconds(p);
    if (eta !== null) worst = Math.max(worst, Math.abs(eta - (100 - s)));
  }
  check(`bytes give a steady estimate (worst error ${worst}s)`, worst < 1.5);
  eq("the file count is still what is shown", p.done, 99);
  eq("the goal is the byte total", p.goal, workTotal);
}

// -- a change of rate is eased in, not jumped to ----------------------------
{
  // 30s at 10/s, then the rate halves.  The estimate must get to the new
  // rate without ever lurching on the way there.
  let p = feed("copy", 100000, 10, 30);
  const t0 = 1000000 + 30000;
  let prev = etaSeconds(p), jump = 0;
  for (let s = 0.25; s <= 60; s += 0.25) {
    p = trackProgress(p, "copy", 300 + Math.round(5 * s), 100000, t0 + s * 1000);
    const eta = etaSeconds(p);
    jump = Math.max(jump, Math.abs(eta - prev) / prev);
    prev = eta;
  }
  check(`no step between two readings exceeds 5% (got ${jump})`, jump < 0.05);
  const want = (100000 - p.done) / 5;
  check(`and it converges on the new rate (got ${prev}, want ~${want})`,
        Math.abs(prev - want) / want < 0.05);
}

// -- the last file ---------------------------------------------------------
eq("finished", etaSeconds({ total: 100,
                            samples: [{t:0,done:0},{t:9e3,done:100}] }), 0);

// -- formatting ------------------------------------------------------------
eq("null", fmtEta(null), "");
eq("sub-second", fmtEta(0), "almost done");
eq("seconds", fmtEta(45), "45s left");
eq("minutes", fmtEta(130), "2m 10s left");
eq("hours", fmtEta(3780), "1h 3m left");

if (failures) { console.error(`${failures} eta check(s) failed`); process.exit(1); }
console.log("eta: all checks passed");
