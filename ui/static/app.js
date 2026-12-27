"use strict";
const TOKEN = window.TOKEN;
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

async function api(path, opts = {}) {
  const r = await fetch(path, {
    ...opts,
    headers: { "x-token": TOKEN, "content-type": "application/json",
               ...(opts.headers || {}) },
  });
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (e) {}
    throw new Error(detail);
  }
  return r.status === 204 ? null : r.json();
}

const fmtBytes = (n) => {
  if (!n && n !== 0) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0; while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n < 10 && i ? n.toFixed(1) : Math.round(n)} ${u[i]}`;
};
const fmtNum = (n) => (n ?? 0).toLocaleString();
const fmtDate = (t) => (t ? t.slice(0, 16).replace("T", " ") : "no date");

// ---------------------------------------------------------------- routing
$$(".tab").forEach((t) => t.onclick = () => {
  $$(".tab").forEach((x) => x.classList.toggle("active", x === t));
  $("#page-gallery").classList.toggle("hidden", t.dataset.page !== "gallery");
  $("#page-config").classList.toggle("hidden", t.dataset.page !== "config");
  if (t.dataset.page === "config") loadConfig();
});

// ---------------------------------------------------------------- gallery
const state = { view: "library", cursor: null, loading: false, done: false,
                items: [], io: null,
                // Ticked right now, by ref.  Deliberately ephemeral: what
                // persists is the *exclusion*, which lives in the databases,
                // so dropping this on a view switch loses nothing.
                sel: new Set(), anchor: null };

async function loadViews() {
  let data;
  try { data = await api("/api/views"); } catch (e) { return; }
  const host = $("#viewlist");
  host.innerHTML = "";
  // The server sends the sections; an older one sending only a flat list still
  // draws, as one unnamed section.
  const groups = data.groups || [{ title: "Folders", views: data.views }];
  for (const g of groups) {
    if (!g.views || !g.views.length) continue;
    if (g.title) {
      const h = document.createElement("div");
      h.className = "side-title";
      h.textContent = g.title;
      host.appendChild(h);
    }
    const ul = document.createElement("ul");
    ul.className = "views";
    for (const v of g.views) {
      const li = document.createElement("li");
      li.className = v.key === state.view ? "active" : "";
      li.title = VIEW_HINTS[v.key] || "";
      li.innerHTML = `<span>${v.label}</span><span class="n">${fmtNum(v.count)}</span>`;
      li.onclick = () => { state.view = v.key; loadViews(); applyMode();
                           resetGrid(); };
      ul.appendChild(li);
    }
    host.appendChild(ul);
  }
}

// Each view is a short label over a rule the label does not give away --
// "Pending copy/move" in particular says nothing about where those files
// currently are, which is: exactly where they were before.
const VIEW_HINTS = {
  source: "Every picture and video found in the source, as it sits there now.",
  library: "Files already copied into the consolidated tree, duplicates "
           + "collapsed.",
  imported: "What the most recent import from a phone, camera or card "
            + "brought into the library.",
  pending: "Everything decided and not yet carried out: files the plan will "
           + "copy out of the source, and files a split will move out of the "
           + "library. Anything you have left in place has already dropped out "
           + "of this list. Nothing here has moved.",
  duplicates: "Files not copied because an identical or pixel-identical twin, "
              + "or a same-named look-alike, was kept instead. Hover a badge "
              + "for the tier.",
  neardupes: "Tier 3: pictures that are visually the same but not identical — "
             + "resized, recompressed or lightly cropped. Grouped into sets; "
             + "tick the ones you do not want kept. Nothing here has been "
             + "deleted or collapsed.",
  other: "Ignored, orphaned or vanished files — nothing to place.",
  nonphotos: "Memes, screenshots and documents the classifier is confident "
             + "about. Ones tagged “pending move” are still in the library.",
  review: "The classifier was not confident either way; decide these by hand. "
          + "Ones tagged “pending move” are still in the library.",
};

function resetGrid() {
  state.cursor = null; state.items = [];
  state.sel.clear(); state.anchor = null;
  // In tree mode the flat grid is not just hidden but finished, so its
  // sentinel observer cannot fire a page load behind the tree's back.
  state.done = tree.on;
  $("#grid").innerHTML = "";
  $("#empty").classList.add("hidden");
  $("#gridwrap").scrollTop = 0;
  if (tree.on) loadTree(); else loadMore();
  renderSel();
  refreshPending();
}

// A file there is still a decision to make about, and so one the user can tick.
// Three kinds qualify: a copy the manifest has not made yet, a move the
// classifier has decided but not carried out, and a member of a near-duplicate
// set, which nothing has acted on at all.  A file already held back stays
// tickable, or there would be no way to select it and press Undo.
const isPending = (it) =>
  !!it.pending || it.excluded || it.action === "near"
  || (it.action === "copy" && !it.copied);

// ------------------------------------------------------------- selection
/** Tick or untick one tile.  With shift, everything between it and the last
 *  tile touched goes the same way. */
function pickItem(it, el, shift) {
  const on = !state.sel.has(it.ref);
  const run = shift && state.anchor ? between(state.anchor, it, el) : [it];
  for (const x of run) {
    if (!isPending(x)) continue;          // a range can cross tiles that cannot
    if (on) state.sel.add(x.ref); else state.sel.delete(x.ref);
  }
  state.anchor = it;
  paintSel();
  renderSel();
}

/** The items between two tiles, in the order they are actually on screen.
 *
 *  In the flat grid that is state.items.  In tree mode the same cells are
 *  spread across per-folder panes, so the DOM is the only thing that knows the
 *  order and the range is taken from the pane the shift-click landed in. */
function between(a, b, el) {
  if (tree.on) {
    const sibs = [...el.parentNode.children].filter((c) => c.item);
    const i = sibs.findIndex((c) => c.item.ref === a.ref);
    const j = sibs.findIndex((c) => c.item.ref === b.ref);
    if (i < 0 || j < 0) return [b];
    return sibs.slice(Math.min(i, j), Math.max(i, j) + 1).map((c) => c.item);
  }
  const i = state.items.findIndex((x) => x.ref === a.ref);
  const j = state.items.findIndex((x) => x.ref === b.ref);
  if (i < 0 || j < 0) return [b];
  return state.items.slice(Math.min(i, j), Math.max(i, j) + 1);
}

/** Every tile currently on screen.
 *
 *  Read from the DOM rather than from state.items, because tree mode never
 *  fills that -- it builds its cells straight into per-folder panes.  Each
 *  cell carries the item it was built from, so this covers both modes. */
const onScreen = () => $$("#gridwrap .cell").filter((el) => el.item);

/** Re-mark the cells already on screen, without rebuilding the grid. */
function paintSel() {
  for (const el of onScreen()) {
    const on = state.sel.has(el.item.ref);
    el.classList.toggle("picked", on);
    const cb = el.querySelector(".pick input");
    if (cb) cb.checked = on;
  }
}

/** The toolbar: what is ticked, and what can be done with it. */
function renderSel() {
  const n = state.sel.size;
  const items = onScreen().map((el) => el.item);
  const pending = items.filter(isPending);
  const picked = items.filter((i) => state.sel.has(i.ref));
  const show = (id, on) => $(id).classList.toggle("hidden", !on);
  $("#selinfo").textContent = n ? `${fmtNum(n)} selected` : "";
  show("#selinfo", n > 0);
  show("#btn-selall", pending.length > 0 && n < pending.length);
  // Only offer the direction that would change something.
  show("#btn-exclude", picked.some((i) => !i.excluded));
  show("#btn-include", picked.some((i) => i.excluded));
  const hold = HOLD_LABELS[state.view] || HOLD_LABELS.default;
  $("#btn-exclude").textContent = hold.label;
  $("#btn-exclude").title = hold.title;
}

// "Leave in place" is true of a pending copy and of a pending move alike, which
// is why it is the default.  In Near duplicates nothing is going to move in the
// first place, so the same button has to name the decision that view is
// actually for.
const HOLD_LABELS = {
  default: { label: "Leave in place",
             title: "Leave these where they are. Applying will skip them, and "
                    + "you can undo this at any time." },
  review:  { label: "Leave in place",
             title: "Keep these in the library. They drop out of the pending "
                    + "list and the split will not move them." },
  nonphotos: { label: "Leave in place",
               title: "Keep these in the library. They drop out of the pending "
                      + "list and the split will not move them." },
  neardupes: { label: "Don't keep",
               title: "Mark these as the copies you do not want. Nothing is "
                      + "deleted -- the mark is recorded against the set so it "
                      + "survives another near-duplicate pass -- and any of "
                      + "them still waiting to be copied will not be." },
};

$("#btn-selall").onclick = () => {
  for (const el of onScreen()) if (isPending(el.item)) state.sel.add(el.item.ref);
  state.anchor = null;
  paintSel(); renderSel();
};
$("#btn-exclude").onclick = () => setExcluded(true);
$("#btn-include").onclick = () => setExcluded(false);

/** Hold back, or release, everything ticked. */
async function setExcluded(excluded) {
  const refs = [...state.sel];
  if (!refs.length) return;
  let r;
  try {
    r = await api("/api/exclude", { method: "POST",
                                    body: JSON.stringify({ refs, excluded }) });
  } catch (e) {
    showModal("Could not change these", `<div class="errors"><div>${
      escapeHtml(e.message)}</div></div>`, [button("Close", "", closeModal)]);
    return;
  }
  // Mark what came back rather than reloading the view: the grid may be
  // thousands of tiles deep and the user is in the middle of working through it.
  const done = new Set(refs.filter((x) => !(r.failed || []).includes(x)));
  // Cleared before the redraw, not after: each replacement cell is built from
  // state.sel, so a selection still standing here comes back ticked.
  state.sel.clear(); state.anchor = null;
  // Pending is the list of what an apply would do, so a file just taken out of
  // it has to leave rather than sit there struck through -- the server has
  // already stopped sending it, and leaving the tile would put the grid out of
  // step with the count above it and with the Apply button.
  const drop = excluded && state.view === "pending";
  for (const el of onScreen()) {
    if (!done.has(el.item.ref)) continue;
    el.item.excluded = excluded;
    if (drop) { state.items = state.items.filter((x) => x.ref !== el.item.ref);
                el.remove(); }
    else redrawCell(el);
  }
  if (drop) updateCount();
  renderSel();
  refreshPending();
  loadViews();
  if (r.failed && r.failed.length) {
    showModal("Some files were not changed",
      `<p>${fmtNum(r.failed.length)} of ${fmtNum(refs.length)} could not be
       updated${r.error ? `: ${escapeHtml(r.error)}` : "."}</p>`,
      [button("Close", "", closeModal)]);
  }
}

/** Swap one cell for a fresh one built from its (now edited) item. */
function redrawCell(el) {
  const fresh = cell(el.item);
  el.replaceWith(fresh);
  // The new tile's thumbnail has not been through the observer yet, and the
  // old one's image is already decoded -- so carry it over rather than
  // re-fetching it.
  const old = el.querySelector(".ph img"), img = fresh.querySelector(".ph img");
  if (old && img && old.src) { img.src = old.src; thumbIO.unobserve(img); }
}

// One observer for the whole grid: thumbnails are fetched only for cells that
// actually scroll into view, which is what keeps a 500k-item folder as cheap
// to browse as a 50-item one.
const thumbIO = new IntersectionObserver((entries) => {
  for (const e of entries) {
    if (!e.isIntersecting) continue;
    const img = e.target;
    thumbIO.unobserve(img);
    const p = img.dataset.path;
    if (!p) continue;
    img.src = `/api/thumb?ref=${p}&size=256&token=${TOKEN}`;
    img.onerror = () => { img.replaceWith(placeholder(img.dataset.kind)); };
  }
}, { rootMargin: "400px" });

function placeholder(kind) {
  const d = document.createElement("div");
  d.className = "none";
  d.textContent = kind === "video" ? "🎬" : "🖼";
  return d;
}

function cell(it) {
  const el = document.createElement("div");
  el.className = "cell";
  const ph = document.createElement("div");
  ph.className = "ph";
  if (it.exists) {
    const img = document.createElement("img");
    img.loading = "lazy"; img.alt = it.name;
    img.dataset.path = it.ref; img.dataset.kind = it.kind;
    ph.appendChild(img); thumbIO.observe(img);
  } else {
    ph.appendChild(placeholder(it.kind));
  }
  el.appendChild(ph);

  if (isPending(it)) {
    const pick = document.createElement("label");
    pick.className = "pick";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.sel.has(it.ref);
    // Without this the click falls through to el.onclick and the lightbox
    // opens over the grid every time a box is ticked.
    pick.onclick = (e) => { e.stopPropagation(); };
    cb.onclick = (e) => { e.stopPropagation(); pickItem(it, el, e.shiftKey); };
    pick.appendChild(cb);
    el.appendChild(pick);
  }

  // Ahead of everything else: "excluded" is the newest answer, and it is the
  // one that says what will actually happen.  There is only ever one badge on a
  // tile, so on a near-duplicate it has to carry the set as well -- the set is
  // the only thing that makes this view readable.
  if (it.excluded)
    el.insertAdjacentHTML("beforeend",
      `<span class="badge hold" title="${escapeHtml(excludedHint(it))}"
         >${it.cluster ? `set ${it.cluster} · ` : ""}left in place</span>`);
  else if (it.cluster)
    el.insertAdjacentHTML("beforeend",
      `<span class="badge near" title="${escapeHtml(tierHint(3))}"
         >set ${it.cluster} · ${it.cluster_size} alike</span>`);
  else if (it.action === "dup")
    el.insertAdjacentHTML("beforeend",
      `<span class="badge dup" title="${escapeHtml(dupHint(it.dup_tier))}"
         >dup · tier ${it.dup_tier ?? "?"}</span>`);
  else if (!it.exists)
    el.insertAdjacentHTML("beforeend", `<span class="badge gone">missing</span>`);
  // Ahead of the video and label badges: what is about to happen to a file is
  // more worth the one badge slot than what kind of file it is.
  else if (it.pending)
    el.insertAdjacentHTML("beforeend",
      `<span class="badge pending" title="${escapeHtml(pendingHint(it))}"
         >pending move · ${escapeHtml(pendingWhere(it))}</span>`);
  else if (it.kind === "video")
    el.insertAdjacentHTML("beforeend", `<span class="badge vid">video</span>`);
  else if (it.label)
    el.insertAdjacentHTML("beforeend", `<span class="badge">${it.label}</span>`);

  const cap = document.createElement("div");
  cap.className = "cap";
  const right = it.p_photo != null
    ? `photo ${(it.p_photo * 100).toFixed(0)}%` : fmtBytes(it.size);
  cap.innerHTML = `<div class="nm">${escapeHtml(it.name)}</div>
    <div class="sub"><span>${fmtDate(it.ts)}</span><span>${right}</span></div>`;
  el.appendChild(cap);
  el.item = it;
  el.classList.toggle("excluded", !!it.excluded);
  el.classList.toggle("picked", state.sel.has(it.ref));
  el.onclick = () => openLightbox(it, el);
  return el;
}

const EXCLUDED_HINT = "You held this one back. Applying skips it and leaves it "
  + "exactly where it is; tick it and press Undo to put it back in the plan.";

const EXCLUDED_NEAR_HINT = "You marked this one as not to keep. It is still in "
  + "the library exactly where it is -- nothing deletes a near-duplicate -- and "
  + "ticking it and pressing Undo takes the mark off again.";

const excludedHint = (it) =>
  it.action === "near" ? EXCLUDED_NEAR_HINT : EXCLUDED_HINT;

// A classifier decision that has been made but not carried out: the file is
// still exactly where it is, and stays there until a split is confirmed.
// "move" is a verdict, not a destination, so both helpers translate it into the
// folder the file would actually land in.
const pendingWhere = (it) =>
  it.pending === "review" ? "review" : (it.pending_label || "non-photo");

const pendingHint = (it) => it.pending === "review"
  ? "The classifier was not confident about this one. Confirming the split "
    + "moves it to Manual review. It is still in the library."
  : `The classifier reads this as ${it.pending_label || "a non-photo"}. `
    + "Confirming the split moves it out of the library. It is still there.";

const escapeHtml = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// What "tier 2" means is not guessable from the badge, and the tier is the
// whole basis on which a file was set aside -- so it is worth a sentence
// wherever it is shown.  Kept in one place so the badge and the lightbox can
// never drift apart.  See "How duplicates are found" in the README.
const TIERS = {
  1: "Tier 1 — identical bytes. Settled by a full SHA-256, so this is the "
     + "same file, not just a similar one.",
  2: "Tier 2 — same image, different metadata. The compressed pixel data is "
     + "identical; only the EXIF/tags differ, as when a copy is re-saved by a "
     + "messenger or a Takeout export.",
  3: "Tier 3 — near-duplicate. Visually the same picture resized, "
     + "recompressed or lightly cropped. Reported for review only, never "
     + "collapsed automatically.",
};
// Tier 3 means two things depending on where it is read.  In the Near
// duplicates view it is a set to review; on a file that was actually set aside
// it is the one case where a look-alike is collapsed -- its name matched too.
const TIER3_COLLAPSED = "Tier 3 — same name, same look. Visually the same "
  + "picture as the kept copy, resized or recompressed, under a matching "
  + "file name. The kept copy is the larger, better-dated one.";
const dupHint = (t) => (t === 3 ? TIER3_COLLAPSED : tierHint(t));
const tierHint = (t) => TIERS[t]
  || "This file was matched as a duplicate, but the manifest did not record "
     + "which tier found it.";

async function loadMore() {
  if (state.loading || state.done) return;
  state.loading = true;
  const p = new URLSearchParams({
    view: state.view, limit: "200", sort: $("#sort").value,
    desc: $("#desc").checked ? "true" : "false",
  });
  if (state.cursor) p.set("cursor", state.cursor);
  if ($("#kind").value) p.set("kind", $("#kind").value);
  if ($("#q").value.trim()) p.set("q", $("#q").value.trim());

  try {
    const data = await api(`/api/files?${p}`);
    if (data.error) {
      $("#empty").textContent = data.error;
      $("#empty").classList.remove("hidden");
    }
    const frag = document.createDocumentFragment();
    for (const it of data.items) { state.items.push(it); frag.appendChild(cell(it)); }
    $("#grid").appendChild(frag);
    state.cursor = data.next;
    state.done = !data.next;
    renderSel();
    updateCount();
    const n = state.items.length;
    if (!n && !data.error) {
      $("#empty").textContent = "Nothing here yet.";
      $("#empty").classList.remove("hidden");
    }
  } catch (e) {
    $("#empty").textContent = e.message;
    $("#empty").classList.remove("hidden");
  } finally { state.loading = false; }
}

/** How many files the flat grid is showing, and whether more are coming.
 *
 *  Read from state.items rather than counted in the DOM, and kept out of
 *  loadMore, because a tile can now also *leave* the grid -- holding a file
 *  back takes it out of Pending -- and the line above the grid has to follow.
 *  In tree mode that line counts folders instead, so it is left alone. */
function updateCount() {
  if (tree.on) return;
  const n = state.items.length;
  $("#gridcount").textContent = n
    ? `${fmtNum(n)}${state.done ? "" : "+"} file${n === 1 ? "" : "s"}` : "";
}

new IntersectionObserver((es) => { if (es[0].isIntersecting) loadMore(); },
  { root: $("#gridwrap"), rootMargin: "600px" }).observe($("#sentinel"));

["#kind", "#sort", "#desc"].forEach((s) => $(s).onchange = resetGrid);
$("#group").onchange = () => { tree.want = $("#group").value;
                               applyMode(); resetGrid(); };
$("#btn-expand").onclick = () => setAllOpen(true);
$("#btn-collapse").onclick = () => setAllOpen(false);
let qt; $("#q").oninput = () => { clearTimeout(qt); qt = setTimeout(resetGrid, 300); };

// ------------------------------------------------------------ folder tree
// The tree is built from a flat list of full directory paths, because that is
// all the server can cheaply produce: one GROUP BY, no recursion.  Nesting,
// the intermediate directories that hold no files of their own, and the
// running totals are all worked out here.
//
// Two things are lazy, and for different reasons.  A folder's *rows* are built
// the first time it is opened, so a 5,000-folder library costs one level of
// DOM at rest instead of five thousand.  A folder's *files* are fetched by an
// IntersectionObserver on its own sentinel, so "Expand all" cannot turn into a
// few hundred simultaneous page requests -- only what you actually scroll to
// is loaded.
const tree = {
  on: false,
  want: "",          // the grouping picked: "", "folder" or "date"
  by: "",            // the one in effect, which the view can narrow
  open: new Set(),   // dirs the user has expanded; survives a filter change
  ctl: new Map(),    // dir -> { node, setOpen }, for expand/collapse all
  panes: new Map(),  // dir -> the paging state of one folder's own files
  roots: [],
  io: null,
};

// These list files the classifier or the near-duplicate pass knows only by
// path, so there is no date to group them by.
const UNDATED_VIEWS = new Set(["nonphotos", "review", "neardupes"]);

function applyMode() {
  // A view with no dates shows folders meanwhile; the pick itself is kept, and
  // applies again on the way back to a view that has them.
  const dated = !UNDATED_VIEWS.has(state.view);
  tree.by = tree.want === "date" && !dated ? "folder" : tree.want;
  $("#group").value = tree.by;
  $("#group option[value=date]").disabled = !dated;
  tree.on = !!tree.by;
  const on = tree.on;
  $("#foldertree").classList.toggle("hidden", !on);
  $("#grid").classList.toggle("hidden", on);
  $("#sentinel").classList.toggle("hidden", on);
  $("#btn-expand").classList.toggle("hidden", !on);
  $("#btn-collapse").classList.toggle("hidden", !on);
}

function node(dir, name) {
  return { dir, name, own: 0, total: 0, srcDir: null, kids: new Map(), kidList: [] };
}

// A directory is only ever queried by the exact string the server handed back
// (`srcDir`), never by one re-joined from segments: `parent` holds a native OS
// path, so on Windows the rebuilt "C:/x/y" would not equal the stored "C:\x\y".
function buildNodes(folders) {
  const root = node("", "");
  for (const f of folders) {
    const raw = String(f.dir).replace(/\\/g, "/");
    const abs = raw.startsWith("/");
    const segs = raw.split("/").filter(Boolean);
    let cur = root, path = "";
    for (const seg of segs) {
      const first = path === "";
      path = first ? (abs ? `/${seg}` : seg) : `${path}/${seg}`;
      let kid = cur.kids.get(seg);
      // The first row of an absolute tree keeps its leading separator, so a
      // source folder reads as "/Volumes/Backup" rather than "Volumes/Backup".
      if (!kid) { kid = node(path, first && abs ? `/${seg}` : seg);
                  cur.kids.set(seg, kid); }
      cur = kid;
    }
    cur.own += f.count;
    cur.srcDir = f.dir;
  }
  seal(root);
  collapseChains(root);
  return root;
}

function seal(n) {
  n.total = n.own;
  n.kidList = [...n.kids.values()].sort(
    (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  for (const k of n.kidList) n.total += seal(k);
  return n.total;
}

// A run of directories that hold nothing but one another -- "/Volumes/Backup/
// Photos", or a library's lone year -- is drawn as a single row.  Without this
// the tree opens on a column of chevrons that each reveal exactly one more
// chevron.
function collapseChains(n) {
  n.kidList = n.kidList.map((k) => {
    let cur = k;
    while (cur.own === 0 && cur.kidList.length === 1) {
      const only = cur.kidList[0];
      only.name = `${cur.name}/${only.name}`;
      cur = only;
    }
    collapseChains(cur);
    return cur;
  });
}

function renderNode(n, depth) {
  const el = document.createElement("div");
  el.className = "fnode";
  const row = document.createElement("div");
  row.className = "frow";
  row.style.paddingLeft = `${10 + depth * 16}px`;
  row.innerHTML = `<span class="chev">▸</span><span class="fname"></span>
                   <span class="n"></span>`;
  $(".fname", row).textContent = n.name;
  $(".n", row).textContent = fmtNum(n.total);
  el.appendChild(row);

  const kids = document.createElement("div");
  kids.className = "fkids hidden";
  el.appendChild(kids);

  let built = false;
  const setOpen = (open) => {
    el.classList.toggle("open", open);
    kids.classList.toggle("hidden", !open);
    if (open && !built) {
      built = true;
      for (const k of n.kidList) kids.appendChild(renderNode(k, depth + 1));
      if (n.own > 0) kids.appendChild(filePane(n, depth + 1));
    }
    if (open) tree.open.add(n.dir); else tree.open.delete(n.dir);
  };
  row.onclick = () => setOpen(kids.classList.contains("hidden"));

  tree.ctl.set(n.dir, { node: n, setOpen });
  if (tree.open.has(n.dir)) setOpen(true);
  return el;
}

function filePane(n, depth) {
  const wrap = document.createElement("div");
  wrap.className = "fpane";
  wrap.style.paddingLeft = `${10 + depth * 16}px`;
  const grid = document.createElement("div");
  grid.className = "grid";
  const sent = document.createElement("div");
  sent.className = "fsent";
  sent.dataset.dir = n.srcDir;
  wrap.append(grid, sent);
  tree.panes.set(n.srcDir, { grid, sent, cursor: null, done: false, loading: false });
  tree.io.observe(sent);
  return wrap;
}

// Opening every level in turn, rather than recursing over the model: a node's
// children do not exist in the DOM until its own setOpen has run, so each
// level has to be rendered before the next one can be addressed.
function setAllOpen(open) {
  if (!open) {
    for (const c of tree.ctl.values()) c.setOpen(false);
    tree.open.clear();
    return;
  }
  let frontier = tree.roots;
  while (frontier.length) {
    const next = [];
    for (const n of frontier) {
      const c = tree.ctl.get(n.dir);
      if (c) c.setOpen(true);
      next.push(...n.kidList);
    }
    frontier = next;
  }
}

function filterParams() {
  const p = new URLSearchParams({ view: state.view, group: tree.by });
  if ($("#kind").value) p.set("kind", $("#kind").value);
  if ($("#q").value.trim()) p.set("q", $("#q").value.trim());
  return p;
}

async function loadTree() {
  if (tree.io) tree.io.disconnect();
  tree.io = new IntersectionObserver((es) => {
    for (const e of es) if (e.isIntersecting) loadFolder(e.target.dataset.dir);
  }, { root: $("#gridwrap"), rootMargin: "400px" });
  tree.ctl.clear(); tree.panes.clear(); tree.roots = [];
  // A reply that arrives after the view or grouping has changed again belongs
  // to a tree nobody is looking at; drawing it would add it to the new one.
  const io = tree.io;

  const host = $("#foldertree");
  host.innerHTML = "";
  const byDate = tree.by === "date";
  $("#gridcount").textContent = byDate ? "reading dates…" : "reading folders…";

  let data;
  try { data = await api(`/api/folders?${filterParams()}`); }
  catch (e) { return io === tree.io && tree.on && treeEmpty(e.message); }
  if (io !== tree.io || !tree.on) return;
  if (data.error) return treeEmpty(data.error);
  if (!data.folders.length) return treeEmpty(
    byDate ? "Nothing here yet." : "No folders here yet.");

  const root = buildNodes(data.folders);
  tree.roots = root.kidList;
  const frag = document.createDocumentFragment();
  for (const n of tree.roots) frag.appendChild(renderNode(n, 0));
  if (root.own > 0) frag.appendChild(filePane(root, 0));   // files at the root
  host.appendChild(frag);

  const f = data.folders.length;
  $("#gridcount").textContent =
    `${fmtNum(f)}${data.truncated ? "+" : ""} ${
      byDate ? "group" : "folder"}${f === 1 ? "" : "s"} · `
    + `${fmtNum(root.total)} files`
    + (data.truncated ? " · too many folders to show them all" : "");
}

function treeEmpty(msg) {
  $("#gridcount").textContent = "";
  $("#empty").textContent = msg;
  $("#empty").classList.remove("hidden");
}

async function loadFolder(dir) {
  const pane = tree.panes.get(dir);
  if (!pane || pane.loading || pane.done) return;
  pane.loading = true;
  const p = filterParams();
  p.set("folder", dir);
  p.set("limit", "200");
  p.set("sort", $("#sort").value);
  p.set("desc", $("#desc").checked ? "true" : "false");
  if (pane.cursor) p.set("cursor", pane.cursor);
  try {
    const data = await api(`/api/files?${p}`);
    const frag = document.createDocumentFragment();
    for (const it of data.items) frag.appendChild(cell(it));
    pane.grid.appendChild(frag);
    pane.cursor = data.next;
    pane.done = !data.next;
  } catch (e) {
    pane.done = true;
    const err = document.createElement("div");
    err.className = "ferr";
    err.textContent = e.message;
    pane.sent.replaceWith(err);
    return;
  } finally {
    pane.loading = false;
  }
  // An observer only fires on a *change* of intersection, so a sentinel that
  // is still on screen after a page lands would never ask for the next one.
  // Re-observing re-delivers the current state and keeps the folder filling.
  tree.io.unobserve(pane.sent);
  if (pane.done) pane.sent.remove(); else tree.io.observe(pane.sent);
}

// ---------------------------------------------------------------- lightbox
//
// Arrow keys page along the grid rather than along `state.items`: in tree mode
// there is no one flat list, and even in flat mode the DOM is the only thing
// that knows the order actually on screen.  The cells are re-read on each move
// instead of captured on open, so a page that lands while the lightbox is up
// extends the run you are walking rather than ending it.
const cells = () => $$(".cell");

let lbAt = -1;     // index into cells(), or -1 when opened from nothing

function openLightbox(it, el) {
  lbAt = el ? cells().indexOf(el) : -1;
  drawLightbox(it);
}

/** Move `n` cells along the grid, if there is one there. */
function stepLightbox(n) {
  if (lbAt < 0) return;
  const all = cells();
  const next = lbAt + n;
  if (next < 0 || next >= all.length) return;
  lbAt = next;
  const el = all[next];
  // Keep the grid under the lightbox in step, so closing it leaves you where
  // you got to rather than back where you started.
  el.scrollIntoView({ block: "nearest" });
  if (el.item) drawLightbox(el.item);
}

function drawLightbox(it) {
  const lb = $("#lightbox"), img = $("#lb-img"), vid = $("#lb-vid");
  const url = `/api/original?ref=${it.ref}&token=${TOKEN}`;
  const isVid = it.kind === "video";
  img.classList.toggle("hidden", isVid);
  vid.classList.toggle("hidden", !isVid);
  if (isVid) { vid.src = it.exists ? url : ""; } else { img.src = it.exists ? url : ""; }

  const bits = [escapeHtml(it.name)];
  if (it.width) bits.push(`${it.width}×${it.height}`);
  bits.push(fmtBytes(it.size), fmtDate(it.ts));
  if (it.ts_source) bits.push(`date from ${it.ts_source}`);
  if (it.reason) bits.push(escapeHtml(it.reason));
  $("#lb-meta").innerHTML =
    `<div>${bits.join(" · ")}</div>
     <div class="p">${escapeHtml(it.path)}</div>
     <div style="margin-top:8px"><a id="lb-reveal">Show in folder</a></div>`;
  $("#lb-reveal").onclick = () =>
    api(`/api/reveal?ref=${it.ref}`).catch(
      (e) => alert(e.message));
  if (it.pending)
    $("#lb-meta").insertAdjacentHTML("beforeend",
      `<div style="margin-top:6px;color:#e0b354">pending move · ${escapeHtml(
         pendingWhere(it))}</div>
       <div class="p" style="color:#e0b354">${escapeHtml(pendingHint(it))}</div>`);
  lb.classList.remove("hidden");

  if (it.id != null) api(`/api/file/${it.id}`).then((d) => {
    if (!d || !d.duplicate_of) return;
    const tier = d.dup_tier ?? it.dup_tier;
    $("#lb-meta").insertAdjacentHTML("beforeend",
      `<div style="margin-top:6px;color:#e0b354">duplicate of ${escapeHtml(
         d.duplicate_of.name)}</div>
       <div class="p" style="color:#e0b354">${escapeHtml(dupHint(tier))}</div>`);
  }).catch(() => {});
}
function closeLightbox() {
  $("#lightbox").classList.add("hidden");
  $("#lb-vid").pause(); $("#lb-vid").src = ""; $("#lb-img").src = "";
  lbAt = -1;
}
$("#lightbox").onclick = (e) => {
  if (e.target.id === "lightbox" || e.target.dataset.close !== undefined) closeLightbox();
};
$("#lb-prev").onclick = (e) => { e.stopPropagation(); stepLightbox(-1); };
$("#lb-next").onclick = (e) => { e.stopPropagation(); stepLightbox(1); };

const lightboxOpen = () => !$("#lightbox").classList.contains("hidden");

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (lightboxOpen()) closeLightbox(); else closeModal();
    return;
  }
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  // A video's own controls own the arrow keys once it has focus, and the
  // search box owns them always; stepping the gallery out from under either
  // would be the wrong answer to the keypress.
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "SELECT"
            || t.tagName === "TEXTAREA" || t.tagName === "VIDEO")) return;
  if (!lightboxOpen()) return;
  e.preventDefault();
  stepLightbox(e.key === "ArrowRight" ? 1 : -1);
});

// ---------------------------------------------------------------- modal
function showModal(title, bodyHtml, footNodes) {
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = bodyHtml;
  const foot = $("#modal-foot"); foot.innerHTML = "";
  (footNodes || []).forEach((n) => foot.appendChild(n));
  $("#modal").classList.remove("hidden");
}
function closeModal() { $("#modal").classList.add("hidden"); }
$("#modal").onclick = (e) => {
  if (e.target.id === "modal" || e.target.dataset.close !== undefined) closeModal();
};
function button(label, cls, fn) {
  const b = document.createElement("button");
  b.className = `act ${cls || ""}`; b.textContent = label; b.onclick = fn;
  return b;
}

// ---------------------------------------------------------------- jobs
const ACTIONS = {
  scan:          { label: "Scan source",        writes: false },
  consolidate:   { label: "Dedup & consolidate", writes: true },
  classify:      { label: "Split non-photos",    writes: true },
  "near-dupes":  { label: "Find near-duplicates", writes: false },
  import:        { label: "Import from device",  writes: true },
};

// Everything needed to redraw the job's state from scratch.  The progress used
// to live only in the modal's DOM, so closing it -- or opening the log, which
// replaces the modal body -- destroyed the bar with no way to get it back.
let live = null;   // { id, action, apply, title, note, es, log[], progress }

// A finished plan waiting to be confirmed.  The confirm button lives in a modal
// the user can dismiss with Escape, and a plan is expensive to produce -- held
// only in that modal, one stray keypress means scanning the whole source again.
let pending = null;   // { action, result }
// Applying both halves is two CLI runs, and only one job runs at a time -- so
// the second waits here until the first has ended.
let chain = [];       // [[action, apply, rescan, applyOnly], ...]
let busy = false;

$$(".act[data-action]").forEach((b) =>
  b.onclick = () => startAction(b.dataset.action));
$("#btn-log").onclick = () => showLog();
$("#jobchip").onclick = () => (busy ? showProgress() : showPlan());

/** First click on an action.  Classify asks about an unfinished plan first;
 *  everything else starts straight away. */
async function startAction(action) {
  if (action === "import") return startImport();
  if (action === "classify") {
    let plan = null;
    // Only an offer. If the lookup fails the run still works, it just costs the
    // pass it would have skipped, so a broken plan check must not block the UI.
    try { plan = await api("/api/plan/classify"); } catch (e) { plan = null; }
    if (plan && plan.exists) return askAboutPlan(plan);
  }
  runAction(action, false);
}

/** A dry run already decided these files and nothing has acted on them yet.
 *  Re-deriving that costs a full pass over the library, so ask before paying. */
function askAboutPlan(plan) {
  const stale = plan.files - plan.reusable;
  const when = plan.made_at
    ? new Date(plan.made_at * 1000).toLocaleString() : "earlier";
  const rows = [];
  const add = (k, v) => rows.push(`<div class="k">${k}</div><div class="v">${v}</div>`);
  add("Decided", `${fmtNum(plan.files)} files`);
  for (const [verdict, n] of Object.entries(plan.counts || {})) {
    add(`&nbsp;&nbsp;${escapeHtml(verdict)}`, fmtNum(n));
  }
  add("Made", escapeHtml(when));

  const note = stale === 0
    ? `<p class="hint">Continuing moves these files without running the
       classifier again — the decisions are already made.</p>`
    : `<p class="hint">Settings have changed since ${fmtNum(stale)} of these
       decisions were made, so continuing will re-check those files. The rest
       are reused.</p>`;

  showModal("Continue the last plan?",
    `<div class="stats">${rows.join("")}</div>${note}
     <p class="hint">Starting fresh throws this away and classifies the whole
     library again.</p>`, [
      button("Start fresh", "ghost", () => runAction("classify", false, true)),
      button("Continue", "primary", () => runAction("classify", false)),
    ]);
}

async function runAction(action, apply, rescan, applyOnly) {
  const meta = ACTIONS[action] || { label: action };
  let job;
  try {
    job = await api(`/api/job/${action}`, {
      method: "POST", body: JSON.stringify({ apply, rescan: !!rescan,
                                             apply_only: !!applyOnly }),
    });
  } catch (e) { chain = []; showModal("Cannot start", `<div class="errors"><div>${
      escapeHtml(e.message)}</div></div>`, [button("Close", "", closeModal)]); return; }

  pending = null;        // superseded: this run is about to produce its own

  follow(job.id, action, apply,
         apply ? `${meta.label} — applying` : `${meta.label} — planning`,
         apply ? "Writing files…"
               : "Reading only. Nothing is written during this step.");
  setBusy(true);
  showProgress();
}

// ----------------------------------------------------------- apply pending
// The plan as it stands, refreshed whenever it could have changed.  Apply is
// deliberately not tied to a run having just finished: half a plan is still a
// plan, and carrying it out now and classifying the rest later is the point.
let pendingSummary = null;

async function refreshPending() {
  let s = null;
  try { s = await api("/api/pending/summary"); } catch (e) { s = null; }
  pendingSummary = s;
  const total = s ? s.copy + s.move : 0;
  const on = state.view === "pending" && total > 0 && !busy;
  $("#btn-apply").classList.toggle("hidden", !on);
  if (on) {
    const bits = [];
    if (s.copy) bits.push(`${fmtNum(s.copy)} to copy`);
    if (s.move) bits.push(`${fmtNum(s.move)} to move`);
    $("#btn-apply").textContent = `Apply \u2014 ${bits.join(" \u00b7 ")}`;
  }
}

$("#btn-apply").onclick = () => {
  const s = pendingSummary;
  if (!s || !(s.copy + s.move)) return;
  const rows = [];
  const add = (k, v, big) => rows.push(
    `<div class="k">${k}</div><div class="v ${big ? "big" : ""}">${v}</div>`);
  if (s.copy) add("Files to copy", fmtNum(s.copy), true);
  if (s.bytes) add("Bytes to write", fmtBytes(s.bytes));
  if (s.move) add("Files to move out of the library", fmtNum(s.move), true);
  if (s.excluded) add("Held back by you", fmtNum(s.excluded));
  showModal("Apply what is decided?",
    `<div class="stats">${rows.join("")}</div>
     <p class="hint">Only the decisions already made are carried out. Anything
     still undecided is left alone, and you can classify it later.</p>`
    + (s.excluded ? `<p class="hint">${fmtNum(s.excluded)} file${
         s.excluded === 1 ? "" : "s"} you held back will stay exactly where
         ${s.excluded === 1 ? "it is" : "they are"}.</p>` : ""),
    [button("Close", "ghost", closeModal),
     button("Apply", "primary", () => applyPending(s))]);
};

function applyPending(s) {
  chain = [];
  // Copies first, and the order matters.  The copy half finishes with an audit
  // that re-copies anything recorded as copied but missing from the library --
  // and a split that has already run looks exactly like that, because the
  // manifest has no idea the classifier moved those files out.  Running the
  // split second leaves the audit nothing to undo.
  if (s.copy) chain.push(["consolidate", true, false, false]);
  if (s.move) chain.push(["classify", true, false, true]);
  const first = chain.shift();
  if (first) runAction(...first);
}

/** Draw the progress modal from `live`, whether or not it was ever open. */
function showProgress() {
  if (!live) return;
  if (!live.es) return showLog();       // the job has finished; nothing to watch
  // Cancelling used to live only in the log modal, two clicks away and behind a
  // button labelled for reading output.  It belongs next to the thing it stops.
  showModal(live.title, progressHtml(live.note),
            [cancelButton(), button("Log", "ghost", showLog),
             button("Hide", "ghost", closeModal)]);
  live.log.forEach(appendLogLine);
  paintProgress();
}

/** The one button that stops a running job.  Shared by both modals so they
 *  cannot disagree about what cancelling does or whether it already happened. */
function cancelButton() {
  const b = button(live.cancelling ? "Stopping…" : "Cancel", "danger", async () => {
    b.disabled = true;
    b.textContent = "Stopping…";
    live.cancelling = true;
    try { await api(`/api/job/${live.id}/cancel`, { method: "POST" }); }
    catch (e) {
      // The job finishing on its own is the usual reason, and is not an error
      // worth a dialog over the progress bar.
      live.cancelling = false;
      b.disabled = false; b.textContent = "Cancel";
      appendLogLine({ text: `could not cancel: ${e.message}`, err: true });
    }
  });
  b.disabled = !!live.cancelling;
  // Stopping is not instant: the job finishes the batch in hand so that what it
  // has already moved is recorded.  Say so before the wait, not after it.
  b.title = live.apply
    ? "Stop after the step in hand, so everything already moved is written to "
      + "the report. Re-run to carry on where it stopped."
    : "Stop the run. Nothing has been written, so re-running starts over.";
  return b;
}

function progressHtml(note) {
  return `<div class="plabel"><span id="pdesc">starting…</span>
            <span class="pright"><span id="peta"></span>
              <span id="pcount"></span></span></div>
          <div class="pbar"><i id="pfill"></i></div>
          <div class="hint">${escapeHtml(note)}</div>
          <div class="logpane" id="plog"></div>`;
}

// ------------------------------------------------------------------- eta
//
// Measured over a sliding window rather than since the job started, because
// none of this work is uniform: the classifier tears through the files its EXIF
// fast path settles and crawls through videos, and a consolidate copies a 2 KB
// thumbnail and a 4 GB movie through the same counter.  An average taken from
// t=0 spends the second half of a run still quoting the first half's rate.
//
// The window alone is not enough for a copy, though: files per second is not a
// rate at all when one file is a million times the size of the next, and the
// estimate lurches every time the mix changes.  So a phase that moves bytes
// reports its progress in bytes (`work` of `workTotal`), and the estimate is
// taken from those; the file count is still what is shown.  What swing is left
// is damped by easing the rate towards each new reading rather than jumping.
const ETA_WINDOW = 30000;    // ms of history a rate is taken over
const ETA_MIN_SPAN = 2000;   // ms of it needed before quoting anything
const ETA_SMOOTH = 5000;     // ms over which a change of rate is eased in

/** Units per ms over the window, or null when there is no rate to speak of. */
function windowRate(s) {
  if (!s || s.length < 2) return null;
  const first = s[0], last = s[s.length - 1];
  const span = last.t - first.t, moved = last.done - first.done;
  // A stalled or barely-started phase has no rate worth extrapolating from.
  // Saying nothing is better than "4h left" because the first two files were
  // slow -- an ETA that swings is worse than no ETA at all.
  if (span < ETA_MIN_SPAN || moved <= 0) return null;
  return moved / span;
}

/** Fold one progress event into the rolling rate window.
 *
 *  `work`/`workTotal` are the phase's progress in bytes, when it reports them;
 *  the samples then count those instead of files.
 */
function trackProgress(prev, desc, done, total, now, work, workTotal) {
  const weighed = workTotal > 0;
  const at = weighed ? work || 0 : done;
  const goal = weighed ? workTotal : total;
  // Every phase is its own countdown. `done` restarts at zero and the work
  // behind each file differs, so carrying samples across a phase boundary
  // would quote the old phase's rate against the new one's remainder.
  let samples = desc === prev.desc ? (prev.samples || []).slice() : [];
  if (samples.length && at < samples[samples.length - 1].done) samples = [];
  const fresh = !samples.length;
  const since = fresh ? 0 : now - samples[samples.length - 1].t;
  samples.push({ t: now, done: at });
  while (samples.length > 2 && samples[0].t < now - ETA_WINDOW) samples.shift();

  const seen = windowRate(samples);
  let rate = seen;
  if (seen !== null && !fresh && prev.rate) {
    rate = prev.rate + (seen - prev.rate) * (1 - Math.exp(-since / ETA_SMOOTH));
  }
  return { desc, done, total, samples, goal, rate };
}

/** Seconds left in the current phase, or null when that cannot be said yet. */
function etaSeconds(p) {
  const s = p.samples;
  const goal = p.goal !== undefined ? p.goal : p.total;
  if (!s || s.length < 2 || !goal) return null;
  const rate = p.rate !== undefined ? p.rate : windowRate(s);
  if (!rate) return null;
  const left = goal - s[s.length - 1].done;
  return left <= 0 ? 0 : left / rate / 1000;
}

function fmtEta(secs) {
  if (secs == null) return "";
  if (secs < 1) return "almost done";
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = Math.round(secs % 60);
  if (h) return `${h}h ${m}m left`;
  if (m) return `${m}m ${s}s left`;
  return `${s}s left`;
}

function follow(jobId, action, apply, title, note) {
  if (live && live.es) live.es.close();
  live = { id: jobId, action, apply, title, note, es: null, log: [],
           progress: { desc: "starting…", done: 0, total: 0, samples: [] } };
  const es = new EventSource(`/api/job/${jobId}/events?token=${TOKEN}`);
  live.es = es;

  es.onmessage = (m) => {
    let ev; try { ev = JSON.parse(m.data); } catch (e) { return; }
    if (ev.t === "log" || ev.t === "error" || ev.t === "start") {
      const entry = { text: ev.t === "start" ? `$ ${ev.cmd}` : ev.msg,
                      err: ev.t === "error" };
      live.log.push(entry);
      appendLogLine(entry);
    } else if (ev.t === "progress") {
      live.progress = trackProgress(live.progress, ev.desc || "working",
                                    ev.done || 0, ev.total || 0, Date.now(),
                                    ev.work, ev.work_total);
      paintProgress();
      if (apply) followAlong();
    } else if (ev.t === "end") {
      es.close(); live.es = null; setBusy(false);
      onJobEnd(action, apply, ev);
    }
  };
  es.onerror = () => { /* server closes the stream at end; nothing to do */ };
}

// How often the gallery is allowed to redraw itself while a job is writing.
// Frequent enough to look live, rare enough that a 500k-row count query is not
// running back to back with the job it is counting.
const FOLLOW_EVERY = 2000;
let followedAt = 0;

/** Keep the gallery current while a job moves files underneath it.
 *
 *  The sidebar counts always refresh -- watching Non-photos tick up is the
 *  point.  The grid only refreshes when the user is looking at a view this job
 *  is changing *and* is at the top of it: reloading underneath someone who has
 *  scrolled away would throw their place away to show them a number.
 */
function followAlong() {
  const now = Date.now();
  if (now - followedAt < FOLLOW_EVERY) return;
  followedAt = now;
  loadViews();
  const watching = ["pending", "nonphotos", "review", "library"]
                  .includes(state.view);
  if (watching && !state.loading && $("#gridwrap").scrollTop < 50) resetGrid();
}

function appendLogLine(entry) {
  const pane = $("#plog");
  if (!pane) return;                  // the modal is closed; live.log still has it
  const d = document.createElement("div");
  if (entry.err) d.className = "err";
  d.textContent = entry.text;
  pane.appendChild(d);
  pane.scrollTop = pane.scrollHeight;
}

const logText = (n) =>
  (n ? live.log.slice(-n) : live.log).map((e) => e.text).join("\n");

/** Paint the current progress into whichever of the two bars exist.
 *
 *  Both are optional: the modal's is gone whenever it is closed or showing
 *  something else, and the chip's only exists while a job is running.
 */
function paintProgress() {
  if (!live) return;
  const { desc, done, total, samples, goal } = live.progress;
  // The bar follows the same measure the estimate does, so that it does not
  // sit still through a long file and then leap.
  const at = samples.length ? samples[samples.length - 1].done : done;
  const pct = goal ? Math.min(100, at / goal * 100)
            : total ? Math.min(100, done / total * 100) : null;
  const count = total ? `${fmtNum(done)} / ${fmtNum(total)}` : fmtNum(done);

  const eta = fmtEta(etaSeconds(live.progress));

  const pd = $("#pdesc"), pc = $("#pcount"), pf = $("#pfill"), pe = $("#peta");
  if (pd) pd.textContent = desc;
  if (pc) pc.textContent = done || total ? count : "";
  if (pf) pf.style.width = pct === null ? "0%" : `${pct}%`;
  if (pe) pe.textContent = eta;

  const cd = $("#chip-desc"), cf = $("#chip-fill"), cp = $("#chip-pct");
  const ce = $("#chip-eta");
  if (cd) cd.textContent = desc;
  if (cf) cf.style.width = pct === null ? "0%" : `${pct}%`;
  if (cp) cp.textContent = pct === null ? count : `${Math.round(pct)}%`;
  if (ce) ce.textContent = eta;
}

function onJobEnd(action, apply, ev) {
  loadViews(); resetGrid();
  const r = ev.result || {};
  // Never start the second half after the first went wrong: a cancel means the
  // user wanted to stop, and a failure means the state is not what the plan
  // was built on.
  const next = chain.shift();
  if (next && !ev.cancelled && ev.returncode === 0) return runAction(...next);
  chain = [];
  if (ev.cancelled) {
    // A cancelled job that got to stop cleanly has real numbers and a report
    // behind it.  Showing only "stopped" would hide files it actually moved.
    const body = r.phase
      ? planHtml(action, r, true) + `<p class="hint">${
          fmtNum(r.remaining || 0)} files were left unclassified. ${
          apply ? "Everything above is in the report — run it again to carry on "
                + "where it stopped."
                : "Nothing was written, so running it again starts over."}</p>`
      : `<p>The job was stopped before it had done anything.</p>`;
    showModal("Cancelled", body, [button("Close", "", closeModal)]); return;
  }
  if (ev.returncode !== 0 && !r.phase) {
    showModal("Failed", `<p>Exit code ${ev.returncode}.</p>
      <div class="logpane">${escapeHtml(logText(40))}</div>`,
      [button("Close", "", closeModal)]); return;
  }

  // Plan finished and this action writes: show what it would do and wait.
  if (!apply && (ACTIONS[action] || {}).writes) {
    pending = { action, result: r };
    renderChip();
    showPlan();
    return;
  }
  showModal(`${actionLabel(action)} — done`, planHtml(action, r, true),
    [button("Close", "primary", closeModal)]);
}

const actionLabel = (a) => (ACTIONS[a] || {}).label || a;

const confirmLabel = (action, r) => action === "consolidate"
  ? `Copy ${fmtNum(r.to_copy ?? 0)} files (${fmtBytes(r.write_bytes ?? 0)})`
  : action === "import"
  ? `Import ${fmtNum(r.to_check ?? 0)} files`
  : `Move ${fmtNum(r.moved ?? 0)} files`;

/** Draw the plan and its confirm button from `pending`, however often asked. */
function showPlan() {
  if (!pending) return;
  const { action, result } = pending;
  if (action === "import") return showImportPlan(result);
  showModal(`${actionLabel(action)} — plan`, planHtml(action, result), [
    // "Close", not "Cancel": the plan is kept on the chip either way, and
    // labelling a dismissal as a cancellation implies it was thrown away.
    button("Close", "ghost", closeModal),
    button(confirmLabel(action, result), "primary", () => runAction(action, true)),
  ]);
}

function planHtml(action, r, done) {
  const rows = [];
  const add = (k, v, big) => rows.push(
    `<div class="k">${k}</div><div class="v ${big ? "big" : ""}">${v}</div>`);
  if (action === "import") {
    if (done && r.applied) {
      add("Imported", fmtNum(r.new), true);
      add("Already in the library", fmtNum(r.known));
      if (r.errors) add("Could not be read", fmtNum(r.errors));
    } else {
      add("Files on the device", fmtNum(r.on_device));
      add("Already checked on an earlier import", fmtNum(r.already_checked));
      add("To transfer and check", `${fmtNum(r.to_check)} (${
        fmtBytes(r.bytes_to_check)})`, true);
      if (r.free_output != null) add("Free on the library drive",
                                     fmtBytes(r.free_output));
      if (r.free_source != null) add("Free on the Source drive",
                                     fmtBytes(r.free_source));
    }
    return `<div class="stats">${rows.join("")}</div>`;
  }
  if (action === "classify") {
    add("Kept in place", fmtNum(r.kept));
    add("Needs review", fmtNum(r.review), true);
    add("Moved as non-photo", fmtNum(r.moved), true);
    add("Total classified", fmtNum(r.total));
  } else {
    add(done ? "Files copied" : "Files to copy", fmtNum(r.to_copy), true);
    add("Bytes to write", fmtBytes(r.write_bytes), true);
    add("Duplicates collapsed", fmtNum(r.duplicates));
    add("Space saved by dedup", fmtBytes(r.saved_bytes));
    add(r.layout === "folders" ? "No usable date" : "Undated → unclassified",
        fmtNum(r.unclassified));
    add("Library folders", r.layout === "folders"
      ? "Original folders" : "Year and month");
    add("Sidecars following", fmtNum(r.sidecars));
    if (r.missing) add("Gone from source", fmtNum(r.missing));
    if (r.errors) add("Errors logged", fmtNum(r.errors));
    if (r.unaccounted) add("Unaccounted for", fmtNum(r.unaccounted));
  }
  const note = done
    ? ""
    : `<p class="hint">Nothing has been written yet. Review the numbers above,
       then confirm.</p>`;
  return `<div class="stats">${rows.join("")}</div>${note}`;
}

function setBusy(on) {
  busy = on;
  $$(".act[data-action]").forEach((b) => b.disabled = on);
  // Applying while a job is running is the one thing the server refuses, so
  // the button goes away rather than offering it.
  refreshPending();
  renderChip();
}

/** The chip is whatever is currently dismissable: a running job's progress, or
 *  a plan waiting to be confirmed.  It is the only way back to either, so it
 *  has to outlive the modal that owns them. */
function renderChip() {
  const chip = $("#jobchip");
  chip.classList.toggle("ready", !busy && !!pending);
  if (busy) {
    chip.classList.remove("hidden");
    chip.title = "Show job progress";
    chip.innerHTML = `<span class="dot"></span>
      <span class="chip-desc" id="chip-desc">starting…</span>
      <span class="chip-bar"><i id="chip-fill"></i></span>
      <span class="chip-pct" id="chip-pct"></span>
      <span class="chip-eta" id="chip-eta"></span>`;
    paintProgress();
  } else if (pending) {
    chip.classList.remove("hidden");
    chip.title = "Reopen the plan and confirm it";
    chip.innerHTML = `<span class="chip-desc"></span>`;
    $(".chip-desc", chip).textContent =
      `Plan ready · ${confirmLabel(pending.action, pending.result)}`;
  } else {
    chip.classList.add("hidden");
    chip.innerHTML = "";
  }
}

function showLog() {
  const text = live ? logText() : "No job has run yet.";
  const foot = [button("Close", "", closeModal)];
  if (live && live.es) foot.unshift(button("Back to progress", "", showProgress));
  if (live && live.es) foot.unshift(cancelButton());
  showModal("Job log", `<div class="logpane">${escapeHtml(text)}</div>`, foot);
}

// ---------------------------------------------------------------- config
const DIRS = [
  ["source_dir", "Source", "Read-only. Never written to."],
  ["output_dir", "Library", "Where the consolidated tree is built."],
  ["nonphoto_dir", "Non-photos", "Confident memes, screenshots, documents."],
  ["review_dir", "Review", "Anything the classifier is unsure about."],
];
const NUMS = ["workers", "keep_above", "move_below", "frames"];
const BOOLS = ["keep_folders", "verify", "live_pairs", "name_match", "deep_pixel",
               "import_to_source", "import_to_library", "import_keep_folders"];
// The chosen device: picked, never typed, so it lives here rather than in an
// input.  device_id is empty when device_path is an ordinary folder.
let deviceCfg = { device_id: "", device_name: "", device_path: "" };

async function loadConfig() {
  const data = await api("/api/config");
  const c = data.config;
  const host = $("#dirs"); host.innerHTML = "";
  for (const [key, label, hint] of DIRS) {
    const free = data.free[key];
    const row = document.createElement("div");
    row.className = "dir";
    row.innerHTML = `<label title="${hint}">${label}</label>
      <input id="cfg-${key}" value="${escapeHtml(c[key] || "")}" placeholder="${hint}">
      <span class="free">${free ? fmtBytes(free.free) + " free" : ""}</span>`;
    const b = button("Browse…", "ghost", () => pickFolder(key));
    row.appendChild(b);
    host.appendChild(row);
  }
  NUMS.forEach((k) => $(`#${k}`).value = c[k]);
  BOOLS.forEach((k) => $(`#${k}`).checked = !!c[k]);
  deviceCfg = { device_id: c.device_id || "", device_name: c.device_name || "",
                device_path: c.device_path || "" };
  $("#cfg-import_source_dir").value = c.import_source_dir || "";
  paintDevice();
  markPickerAvailability();
  renderErrors(data.errors);
  $("#cfgpath").textContent = `Saved in ${data.config_path}`;
}

// pywebview exposes the real OS folder dialog.  In a browser tab there is no
// such thing, and the bridge can also be missing in the native window if it
// failed to build, so say which it is rather than appearing to do nothing.
function hasPicker() {
  return !!(window.pywebview && window.pywebview.api
            && typeof window.pywebview.api.pick_folder === "function");
}

async function pickFolder(key) {
  const input = $(`#cfg-${key}`);
  if (hasPicker()) {
    try {
      const p = await window.pywebview.api.pick_folder(input.value || "");
      if (p) { input.value = p; return; }
      return;                       // the user cancelled the dialog
    } catch (e) {
      renderErrors([`Folder picker failed: ${e.message || e}. `
                    + `Type or paste the path instead.`]);
    }
  }
  input.focus();
  input.select();
}

function markPickerAvailability() {
  if (hasPicker()) return;
  $$("#dirs button, #btn-pick-import-dir").forEach((b) => {
    b.textContent = "Paste path";
    b.title = "The native folder picker is only available in the desktop "
            + "window. Type or paste the full path here.";
  });
}

function renderErrors(errs) {
  const box = $("#cfgerrors"); box.innerHTML = "";
  (errs || []).forEach((e) => {
    const d = document.createElement("div"); d.textContent = e; box.appendChild(d);
  });
}

$("#save").onclick = async () => {
  const body = {};
  DIRS.forEach(([k]) => body[k] = $(`#cfg-${k}`).value.trim());
  NUMS.forEach((k) => body[k] = parseFloat($(`#${k}`).value));
  BOOLS.forEach((k) => body[k] = $(`#${k}`).checked);
  Object.assign(body, deviceCfg);
  body.import_source_dir = $("#cfg-import_source_dir").value.trim();
  try {
    const data = await api("/api/config", { method: "POST", body: JSON.stringify(body) });
    renderErrors(data.errors);
    $("#saved").textContent = data.errors.length ? "Saved (with warnings)" : "Saved";
    setTimeout(() => $("#saved").textContent = "", 2500);
    // The plan was computed against the old directories; it no longer describes
    // what would happen, so it must not stay one click from being applied.
    pending = null; renderChip();
    loadViews(); resetGrid();
  } catch (e) { renderErrors([e.message]); }
};

$("#clearthumbs").onclick = async () => {
  const r = await api("/api/thumbs/clear", { method: "POST" });
  $("#saved").textContent = `Removed ${fmtNum(r.removed)} thumbnails`;
  setTimeout(() => $("#saved").textContent = "", 2500);
};

// ---------------------------------------------------------------- import
function deviceLabel(d) {
  if (!d.device_path) return "";
  return d.device_id ? `${d.device_name} · ${d.device_path}` : d.device_path;
}

function paintDevice() {
  $("#cfg-device").value = deviceLabel(deviceCfg);
}

const looksLikeIphone = (name) => /iphone|ipad|apple/i.test(name || "");

$("#btn-pick-card").onclick = async () => {
  // An SD card or a camera that mounts as a drive is just a folder.
  if (!hasPicker()) {
    const p = prompt("Path of the card or camera folder (e.g. F:\\DCIM)",
                     deviceCfg.device_id ? "" : deviceCfg.device_path);
    if (p) setDevice("", "", p.trim());
    return;
  }
  const p = await window.pywebview.api.pick_folder(
    deviceCfg.device_id ? "" : deviceCfg.device_path);
  if (p) setDevice("", "", p);
};

function setDevice(id, name, path) {
  const folderName = path.replace(/[\\/]+$/, "").split(/[\\/]/).pop() || "card";
  deviceCfg = { device_id: id, device_name: name || folderName, device_path: path };
  paintDevice();
  renderErrors(["Device chosen. Press Save settings to keep it."]);
}

$("#btn-pick-device").onclick = () => pickDevice();
$("#btn-pick-import-dir").onclick = () => pickFolder("import_source_dir");

async function pickDevice() {
  showModal("Choose a phone or camera", `<p class="hint">Looking for devices…</p>`,
    [button("Cancel", "ghost", closeModal)]);
  let r;
  try { r = await api("/api/devices"); }
  catch (e) { r = { devices: [], error: e.message }; }
  if (!r.devices.length) {
    showModal("Choose a phone or camera", `<p>${escapeHtml(r.error ||
      "No phone or camera found. Plug it in with a USB cable and unlock it. "
      + "An iPhone asks whether to trust this computer: tap Trust. An "
      + "Android phone may need \"File transfer\" chosen in its USB "
      + "notification.")}</p>`, [
      button("Try again", "", pickDevice), button("Close", "ghost", closeModal)]);
    return;
  }
  const body = document.createElement("div");
  body.className = "devlist";
  r.devices.forEach((d) => {
    const b = button(d.name, "ghost", () => browseDevice(d, ""));
    body.appendChild(b);
  });
  showModal("Choose a phone or camera", "", [button("Cancel", "ghost", closeModal)]);
  $("#modal-body").appendChild(body);
}

async function browseDevice(dev, path) {
  showModal(dev.name, `<p class="hint">Reading folders…</p>`,
            [button("Cancel", "ghost", closeModal)]);
  let r;
  try {
    r = await api(`/api/devices/folders?id=${encodeURIComponent(dev.id)}`
      + `&path=${encodeURIComponent(path)}&name=${encodeURIComponent(dev.name)}`);
  } catch (e) { r = { folders: [], error: e.message }; }
  const up = path.split("/").slice(0, -1).join("/");
  const foot = [button("Cancel", "ghost", closeModal)];
  if (path) foot.unshift(button("Back", "ghost", () => browseDevice(dev, up)));
  if (path) foot.push(button("Use this folder", "primary", () => {
    setDevice(dev.id, dev.name, path); closeModal();
  }));
  const hint = path ? "" : `<p class="hint">Pick the storage, then the
    folder your photos are in — usually DCIM.</p>`;
  showModal(dev.name, `<div class="crumbs">${escapeHtml(dev.name)}${
      path ? " / " + escapeHtml(path) : ""}</div>${hint}${
      r.error ? `<div class="errors"><div>${escapeHtml(r.error)}</div></div>` : ""}`,
    foot);
  const list = document.createElement("div");
  list.className = "devlist";
  r.folders.forEach((f) => list.appendChild(button(f, "ghost",
    () => browseDevice(dev, path ? `${path}/${f}` : f))));
  if (!r.folders.length && !r.error) {
    list.innerHTML = `<p class="hint">No folders in here.</p>`;
  }
  $("#modal-body").appendChild(list);
}

/** Before planning an import, make sure the device is actually there: a
 *  locked phone fails deep inside the job with a far less useful message. */
async function startImport() {
  const cfg = (await api("/api/config")).config;
  if (!cfg.device_path) {
    showModal("Import from device", `<p>Choose your phone, camera or card in
      Settings first.</p>`, [
      button("Open Settings", "primary", () => {
        closeModal();
        $$(".tab").find((t) => t.dataset.page === "config").click();
      }),
      button("Close", "ghost", closeModal)]);
    return;
  }
  if (cfg.device_id) {
    let r;
    try { r = await api("/api/devices"); } catch (e) { r = { devices: [] }; }
    if (!r.devices.some((d) => d.id === cfg.device_id)) {
      showModal("Import from device", `<p>Connect ${escapeHtml(cfg.device_name)}
        and unlock it.${looksLikeIphone(cfg.device_name)
          ? " If it asks whether to trust this computer, tap Trust." : ""}</p>`,
        [button("Try again", "primary", () => { closeModal(); startImport(); }),
         button("Close", "ghost", closeModal)]);
      return;
    }
  }
  runAction("import", false);
}

async function showImportPlan(r) {
  const cfg = (await api("/api/config").catch(() => ({ config: {} }))).config;
  const iphone = looksLikeIphone(cfg.device_name) ? `<div class="callout">On an
    iPhone, set <b>Settings → Photos → Transfer to Mac or PC</b> to <b>Keep
    Originals</b>. On <i>Automatic</i> the phone converts photos while sending,
    so they no longer match the copies you already have and come in again.</div>`
    : "";
  const nothing = !r.to_check;
  const body = `<p class="hint">From ${escapeHtml(deviceLabel(cfg))}</p>
    ${planHtml("import", r)}
    <div class="import-targets">
      <label class="check"><input type="checkbox" id="imp-src" ${
        cfg.import_to_source ? "checked" : ""}> Into Source</label>
      <div class="path">${escapeHtml(cfg.import_source_dir
        || (cfg.source_dir ? `${cfg.source_dir}\\${cfg.device_name || ""}`
                           : "(no Source folder set)"))}${
        cfg.import_keep_folders ? "\\…" : ""}</div>
      <label class="check"><input type="checkbox" id="imp-lib" ${
        cfg.import_to_library ? "checked" : ""}> Into the library</label>
      <div class="path">${escapeHtml(cfg.output_dir || "")}\\${
        cfg.keep_folders ? "" : "YYYY\\MM\\"}…</div>
    </div>${iphone}
    <p class="hint">${nothing ? "Nothing new to bring in."
      : "Nothing has been copied yet. Files the library already has are "
      + "checked and skipped."}</p>`;
  const go = button(confirmLabel("import", r), "primary", async () => {
    const targets = { import_to_source: $("#imp-src").checked,
                      import_to_library: $("#imp-lib").checked };
    try {
      await api("/api/config", { method: "POST", body: JSON.stringify(targets) });
    } catch (e) { /* the job's own check will say what is wrong */ }
    runAction("import", true);
  });
  showModal("Import from device — plan", body,
            [button("Close", "ghost", closeModal), go]);
  const sync = () => {
    go.disabled = nothing || !($("#imp-src").checked || $("#imp-lib").checked);
  };
  $("#imp-src").onchange = sync; $("#imp-lib").onchange = sync; sync();
}

// ---------------------------------------------------------------- boot
(async function boot() {
  applyMode();
  await loadViews();
  resetGrid();
  const { current } = await api("/api/job").catch(() => ({ current: null }));
  if (current && current.running) {
    const meta = ACTIONS[current.action] || { label: current.action };
    follow(current.id, current.action, current.apply,
           `${meta.label} — in progress`,
           "Reconnected to a job already running.");
    setBusy(true);
    showProgress();
  }
  const cfg = await api("/api/config").catch(() => null);
  // Only when there is nothing to show yet.  A source drive that is merely
  // unplugged is reported when an action that needs it is started.
  if (cfg && (!cfg.config.source_dir || !cfg.config.output_dir)) {
    $$(".tab").find((t) => t.dataset.page === "config").click();
  }
})();
