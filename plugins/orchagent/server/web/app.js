/* orchAgent Mission Control — vanilla JS, no build step. */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let FAMILY_ORDER = [];  // from the inventory (<state_dir>/families.json)
const famColor = (f) => { const i = FAMILY_ORDER.indexOf(f); return i >= 0 ? `var(--s${i + 1})` : "var(--other)"; };
const STATE_LABEL = { working: "Working", needs_input: "Needs input", open: "Open · idle", idle: "Idle", archived: "Archived" };

let INV = null, INSIGHTS = {}, INBOX = [], SREQ = [], RELAY = {};
const ui = { projSort: "lastActivity", projAsc: false, heat: "both", plan: null, threadFilter: "" };

const ts = (s) => (s ? new Date(s).getTime() : 0);
function ago(s) {
  if (!s) return "—";
  const d = (Date.now() - ts(s)) / 1000;
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.floor(d / 60)}m ago`;
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
  if (d < 86400 * 30) return `${Math.floor(d / 86400)}d ago`;
  if (d < 86400 * 365) return `${Math.floor(d / 86400 / 30)}mo ago`;
  return `${(d / 86400 / 365).toFixed(1)}y ago`;
}
const days = (s) => (s ? (Date.now() - ts(s)) / 86400000 : Infinity);
const money = (v) => (v == null ? "—" : v >= 1000 ? `$${(v / 1000).toFixed(1)}k` : `$${v.toFixed(v < 10 ? 2 : 0)}`);
const num = (v) => (v == null ? "—" : v >= 10000 ? `${(v / 1000).toFixed(0)}k` : v >= 1000 ? `${(v / 1000).toFixed(1)}k` : String(v));
const localDay = (d) => { const x = new Date(d); return `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, "0")}-${String(x.getDate()).padStart(2, "0")}`; };
const pill = (st) => `<span class="pill st-${st}"><span class="dot"></span>${STATE_LABEL[st] || st}</span>`;
const famTag = (f) => `<span class="fam"><i style="background:${famColor(f)}"></i>${esc(f)}</span>`;

/* ---------- tooltip ---------- */
const tip = $("#tip");
document.addEventListener("mousemove", (e) => {
  const t = e.target.closest("[data-tip]");
  if (!t) { tip.hidden = true; return; }
  // data-tip was escaped once, and the attribute decoded it again: escape all of it, then allow only <b>/<br>
  tip.innerHTML = esc(t.dataset.tip).replace(/&lt;(\/?b|br)&gt;/g, "<$1>");
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let x = e.clientX + 14, y = e.clientY + 14;
  if (x + r.width > innerWidth - 8) x = e.clientX - r.width - 14;
  if (y + r.height > innerHeight - 8) y = e.clientY - r.height - 14;
  tip.style.left = x + "px"; tip.style.top = y + "px";
});

/* ---------- data ---------- */
async function load(refresh = false) {
  $("#scanInfo").textContent = refresh ? "scanning…" : $("#scanInfo").textContent;
  const [inv, ins, inbox] = await Promise.all([
    fetch("/api/inventory" + (refresh ? "?refresh=1" : "")).then((r) => r.json()),
    fetch("/api/insights").then((r) => r.json()).catch(() => ({})),
    fetch("/api/inbox").then((r) => r.json()).catch(() => []),
  ]);
  INV = inv; INSIGHTS = ins; INBOX = inbox;
  FAMILY_ORDER = inv.familyOrder || [];
  DISPATCHER = await fetch("/api/dispatcher").then((r) => r.json()).catch(() => ({}));
  await loadRequests();
  await loadManaged();
  INV.projects.forEach((p) => (p._cost = p.claudeCost || 0));
  render();
}
function render() {
  $("#scanInfo").textContent = `scanned ${ago(INV.generatedAt)} · ${INV.scanSeconds}s`;
  fillSelects();
  renderOverview(); renderProjects(); renderSessions(); renderPlans(); renderInbox(); renderPicker();
}
function fillSelects() {
  const names = INV.projects.map((p) => p.name);
  const withSess = INV.projects.filter((p) => p.sessions).map((p) => p.name);
  const withPlans = INV.projects.filter((p) => p.plans.length).map((p) => p.name);
  const fams = [...new Set(INV.projects.map((p) => p.family))].sort((a, b) => (FAMILY_ORDER.indexOf(a) + 99) % 107 - (FAMILY_ORDER.indexOf(b) + 99) % 107);
  const fill = (sel, opts, first) => { const el = $(sel), v = el.value; el.innerHTML = `<option value="">${first}</option>` + opts.map((o) => `<option>${esc(o)}</option>`).join(""); el.value = v; };
  fill("#projFamily", fams, "All families");
  fill("#sessProject", withSess, "All projects");
  fill("#planProject", withPlans, "All projects");
}

/* ---------- overview ---------- */
function renderOverview() {
  const P = INV.projects, S = INV.sessions;
  const live = S.filter((s) => s.live), working = S.filter((s) => s.state === "working");
  const active7 = P.filter((p) => days(p.lastActivity) <= 7).length;
  const dirtyRepos = P.filter((p) => p.git && p.git.dirty > 0);
  const dirty = dirtyRepos.reduce((a, p) => a + p.git.dirty, 0);
  const spend = S.reduce((a, s) => a + (s.cost || 0), 0);
  const spend7 = S.filter((s) => days(s.lastActivityAt) <= 7).reduce((a, s) => a + (s.cost || 0), 0);
  const wts = P.reduce((a, p) => a + Math.max(0, ((p.git && p.git.worktrees) || 1) - 1), 0);
  const kpis = [
    ["Projects", P.length, `${P.filter((p) => p.git).length} git repos · ${active7} active this week`],
    ["Live sessions", live.length, `${working.length} working right now`],
    ["Claude sessions", S.length, `${S.filter((s) => days(s.lastActivityAt) <= 7).length} touched in 7 days`],
    ["Claude spend", money(spend), `${money(spend7)} in sessions active ≤7d`],
    ["Uncommitted files", num(dirty), `across ${dirtyRepos.length} repos`],
    ["Extra worktrees", wts, "beyond each repo's main checkout"],
  ];
  $("#kpis").innerHTML = kpis.map(([l, v, s]) => `<div class="kpi"><div class="label">${l}</div><div class="value">${v}</div><div class="sub">${s}</div></div>`).join("");

  // briefing
  const b = INSIGHTS.briefing;
  $("#briefing").innerHTML = b ? mdToHtml(b) : `<p class="muted">No briefing yet — ask me in the orchAgent session to write one.</p>`;
  $("#briefTs").textContent = INSIGHTS.updatedAt ? `written ${ago(INSIGHTS.updatedAt)}` : "";

  // attention: orchestrator-written items first, then computed signals
  const items = [...(INSIGHTS.attention || [])];
  computedAttention().forEach((c) => { if (!items.some((i) => i.key && i.key === c.key)) items.push(c); });
  const sevRank = { critical: 0, serious: 1, warning: 2, info: 3, good: 4 };
  items.sort((a, b) => (sevRank[a.severity] ?? 3) - (sevRank[b.severity] ?? 3));
  const icon = { critical: "!", serious: "!", warning: "!", info: "i", good: "✓" };
  $("#attention").innerHTML = items.map((i) => { const sev = icon[i.severity] ? i.severity : "info"; return `<li><span class="sev ${sev}" title="${sev}">${icon[sev]}</span>
    <div><div class="t">${i.project ? `<a href="#" data-proj="${esc(i.project)}">${esc(i.project)}</a> · ` : ""}${esc(i.title)}</div>${i.detail ? `<div class="d">${esc(i.detail)}</div>` : ""}</div></li>`; }).join("") || `<li class="empty">Nothing flagged.</li>`;
  $("#attnCount").textContent = `${items.length} items`;

  // live
  const agents = (INBOX || []).filter((m) => m.status === "working");
  const agentCards = agents.map((m) => `<div class="livecard" data-goinbox="${esc(m.id)}">
      <div class="row"><span class="pill st-working"><span class="dot"></span>Inbox agent · ${esc((m.progress || {}).mode || "")}</span><span class="muted small">${ago((m.progress || {}).ts)}</span></div>
      <div class="title">${esc(m.text.slice(0, 90))}</div>
      <div class="muted small">${esc(msgProjects(m).join(", ") || "general")} · ${(m.progress || {}).tools || 0} tool calls</div>
      <div class="snip">${esc((m.progress || {}).text || "")}</div>
      <div style="margin-top:6px"><button class="ghost danger small" data-stopagent="${esc(m.id)}" ${m.stopRequested ? "disabled" : ""}>${m.stopRequested ? "Stopping…" : "■ Stop"}</button></div>
    </div>`).join("");
  $("#liveGrid").innerHTML = agentCards + (live.length ? live.map((s) => `<div class="livecard" data-sess="${esc(s.id)}">
      <div class="row">${pill(s.state)}<span class="muted small">${ago(s.lastActivityAt)}</span></div>
      <div class="title">${esc(s.title)}</div>
      <div class="muted small">${esc(s.project || s.cwd)}${s.branch ? ` · <span class="mono">${esc(s.branch)}</span>` : ""} · ${esc(s.model || "")}${s.effort ? ` · ${esc(s.effort)}` : ""} · ${s.userTurns ?? 0} turns${s.subagents ? ` · ${s.subagents} subagents` : ""}</div>
      ${s.lastAssistantText ? `<div class="snip">${esc(s.lastAssistantText)}</div>` : ""}
      <div style="margin-top:6px;display:flex;gap:6px;align-items:center;flex-wrap:wrap">${sessControls(s)}</div>${sessReqStatus(s)}
    </div>`).join("") : agents.length ? "" : `<div class="empty">No Claude Code processes are running.</div>`);

  renderHeatmap(); renderSpend(); renderFamilies(); renderManaged();
  if (INV.comms) { renderMaster(); renderTeam(); renderComms(); }
}

function computedAttention() {
  const out = [];
  for (const p of INV.projects) {
    const g = p.git; if (!g) continue;
    const recent = days(p.lastActivity) <= 30;
    if (g.dirty >= 30 && recent) out.push({ key: `dirty:${p.name}`, severity: "serious", project: p.name, title: `${g.dirty} uncommitted files`, detail: `On ${g.branch}; active ${ago(p.lastActivity)}. Risky to leave unsaved work this large.` });
    else if (g.dirty >= 30) out.push({ key: `dirty:${p.name}`, severity: "warning", project: p.name, title: `${g.dirty} uncommitted files in a dormant repo`, detail: `Last activity ${ago(p.lastActivity)}.` });
    if (g.worktrees > 10) out.push({ key: `wt:${p.name}`, severity: "warning", project: p.name, title: `${g.worktrees} git worktrees`, detail: "Likely leftovers from agent runs — worth a cleanup pass." });
    if (g.branch === "HEAD") out.push({ key: `head:${p.name}`, severity: "info", project: p.name, title: "Detached HEAD / no commits", detail: g.dirty ? `${g.dirty} files not on any branch.` : "" });
    if (g.ahead > 0) out.push({ key: `ahead:${p.name}`, severity: "warning", project: p.name, title: `${g.ahead} commits not pushed`, detail: `Branch ${g.branch} is ahead of its upstream.` });
  }
  for (const s of INV.sessions) if (s.state === "needs_input") out.push({ key: `ni:${s.id}`, severity: "serious", project: s.project, title: `Session waiting on you: ${s.title}` });
  return out;
}

function renderHeatmap() {
  const N = 30, today = new Date();
  const dayKeys = [...Array(N)].map((_, i) => localDay(today.getTime() - (N - 1 - i) * 86400000));
  const turnsBy = {};
  for (const s of INV.sessions) {
    if (!s.project) continue;
    const t = (turnsBy[s.project] ||= {});
    for (const [d, n] of Object.entries(s.turnsByDay || {})) t[d] = (t[d] || 0) + n;
  }
  const rows = INV.projects.map((p) => {
    const c = (p.git && p.git.commitsByDay) || {}, t = turnsBy[p.name] || {};
    const vals = dayKeys.map((d) => ({ d, c: c[d] || 0, t: t[d] || 0 }));
    const total = vals.reduce((a, v) => a + metric(v), 0);
    return { p, vals, total };
  }).filter((r) => r.total > 0).sort((a, b) => b.total - a.total).slice(0, 22);
  function metric(v) { return ui.heat === "turns" ? v.t : ui.heat === "commits" ? v.c : v.t + v.c * 3; }
  const max = Math.max(1, ...rows.flatMap((r) => r.vals.map(metric)));
  const step = (v) => (v <= 0 ? 0 : Math.min(7, 1 + Math.floor((Math.sqrt(v) / Math.sqrt(max)) * 6.999)));
  const cols = `180px repeat(${N}, minmax(14px, 1fr)) 60px`;
  let h = `<div class="heat" style="grid-template-columns:${cols}"><div></div>`;
  dayKeys.forEach((d, i) => { const dt = new Date(d + "T12:00"); h += `<div class="day">${i % 5 === 4 || i === N - 1 ? dt.getDate() : dt.getDate() === 1 ? dt.toLocaleString(undefined, { month: "short" }) : ""}</div>`; });
  h += `<div class="day">total</div>`;
  for (const r of rows) {
    h += `<div class="lab" data-proj="${esc(r.p.name)}" title="${esc(r.p.name)}"><span class="fam"><i style="background:${famColor(r.p.family)}"></i>${esc(r.p.name)}</span></div>`;
    for (const v of r.vals) {
      const label = new Date(v.d + "T12:00").toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
      h += `<div class="cell" style="background:var(--seq${step(metric(v))})" data-tip="<b>${esc(r.p.name)}</b><br>${label}<br>${v.t} Claude turns · ${v.c} commits"></div>`;
    }
    h += `<div class="num small muted">${r.total}</div>`;
  }
  h += `</div><div class="legend">less ${[0, 1, 2, 3, 4, 5, 6, 7].map((i) => `<span class="sw" style="background:var(--seq${i})"></span>`).join("")} more
    <span style="margin-left:12px">${ui.heat === "both" ? "Combined = Claude turns + 3 × commits" : ui.heat === "turns" ? "Your prompts to Claude per day" : "Commits per day (all branches)"}</span></div>`;
  $("#heatmap").innerHTML = rows.length ? h : `<div class="empty">No activity in the last 30 days.</div>`;
}

function renderSpend() {
  const rows = INV.projects.filter((p) => p._cost > 0).sort((a, b) => b._cost - a._cost).slice(0, 12);
  const max = Math.max(1, ...rows.map((r) => r._cost));
  $("#spendChart").innerHTML = rows.map((p) => `<div class="hbar"><span class="n" data-proj="${esc(p.name)}">${esc(p.name)}</span>
    <div class="track"><div class="fill" style="width:${(p._cost / max) * 100}%" data-tip="<b>${esc(p.name)}</b><br>${money(p._cost)} across ${p.sessions} sessions"></div></div>
    <span class="v">${money(p._cost)}</span></div>`).join("") || `<div class="empty">No cost records found.</div>`;
}

function renderFamilies() {
  const fams = {};
  for (const p of INV.projects) {
    const f = (fams[p.family] ||= { active: 0, recent: 0, dormant: 0 });
    const d = days(p.lastActivity);
    if (d <= 14) f.active++; else if (d <= 90) f.recent++; else f.dormant++;
  }
  const order = Object.keys(fams).sort((a, b) => { const ia = FAMILY_ORDER.indexOf(a), ib = FAMILY_ORDER.indexOf(b); return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib); });
  const max = Math.max(...order.map((f) => fams[f].active + fams[f].recent + fams[f].dormant));
  // single hue per family; opacity steps encode recency (labelled in legend), never color alone
  $("#familyChart").innerHTML = order.map((f) => {
    const v = fams[f], tot = v.active + v.recent + v.dormant, w = (n) => (n / max) * 100;
    const seg = (n, op, lab) => n ? `<span style="width:${w(n)}%;background:${famColor(f)};opacity:${op}" data-tip="<b>${esc(f)}</b><br>${n} ${lab}"></span>` : "";
    return `<div class="hbar"><span class="n">${famTag(f)}</span><div class="stackbar">${seg(v.active, 1, "active ≤14d")}${seg(v.recent, .55, "touched 15–90d")}${seg(v.dormant, .22, "dormant >90d")}</div>
      <span class="v">${v.active} / ${tot}</span></div>`;
  }).join("") + `<div class="legend"><span class="sw" style="background:var(--text-secondary)"></span>active ≤14d <span class="sw" style="background:var(--text-secondary);opacity:.55"></span>15–90d <span class="sw" style="background:var(--text-secondary);opacity:.22"></span>dormant · value = active / total</div>`;
}

/* ---------- projects ---------- */
function sparkline(byDay) {
  const N = 90, w = 120, h = 22, today = Date.now();
  const vals = [...Array(N)].map((_, i) => (byDay || {})[localDay(today - (N - 1 - i) * 86400000)] || 0);
  const max = Math.max(...vals);
  if (!max) return `<span class="tert small">—</span>`;
  const bw = w / N;
  const bars = vals.map((v, i) => v ? `<rect x="${(i * bw).toFixed(1)}" y="${(h - (v / max) * h).toFixed(1)}" width="${Math.max(1, bw - .4).toFixed(1)}" height="${((v / max) * h).toFixed(1)}" rx=".5" fill="var(--s1)"/>` : "").join("");
  const total = vals.reduce((a, b) => a + b, 0);
  return `<svg width="${w}" height="${h}" data-tip="${total} commits in 90 days · peak ${max}/day"><rect width="${w}" height="${h}" fill="transparent"/>${bars}</svg>`;
}
function renderProjects() {
  const q = $("#projSearch").value.toLowerCase(), fam = $("#projFamily").value, act = $("#projActivity").value;
  const onlyClaude = $("#projClaude").checked, onlyDirty = $("#projDirty").checked;
  let rows = INV.projects.filter((p) => {
    if (q && !(`${p.name} ${p.summary || ""} ${p.stacks.join(" ")}`.toLowerCase().includes(q))) return false;
    if (fam && p.family !== fam) return false;
    const d = days(p.lastActivity);
    if (act === "stale" ? d <= 90 : act && d > +act) return false;
    if (onlyClaude && !p.sessions) return false;
    if (onlyDirty && !(p.git && p.git.dirty)) return false;
    return true;
  });
  const key = { name: (p) => p.name.toLowerCase(), family: (p) => p.family, branch: (p) => (p.git && p.git.branch) || "", dirty: (p) => (p.git ? p.git.dirty : -1),
    sessions: (p) => p.sessions, cost: (p) => p._cost, lastActivity: (p) => ts(p.lastActivity) }[ui.projSort];
  rows.sort((a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * (ui.projAsc ? 1 : -1); });
  $$("#projTable th").forEach((th) => { th.classList.toggle("sorted", th.dataset.sort === ui.projSort); th.classList.toggle("asc", ui.projAsc); });
  $("#projCount").textContent = `${rows.length} of ${INV.projects.length}`;
  $("#projTable tbody").innerHTML = rows.map((p) => {
    const g = p.git;
    return `<tr data-proj="${esc(p.name)}">
      <td><div class="pname">${esc(p.name)}${p.liveSessions ? ` <span class="pill st-working" style="margin-left:4px"><span class="dot"></span>${p.liveSessions} live</span>` : ""}${p.priority ? ` <span class="chip">P${esc(p.priority)}</span>` : ""}</div><div class="psum">${esc(p.summary || "")}</div></td>
      <td>${famTag(p.family)}</td>
      <td>${p.stacks.slice(0, 3).map((s) => `<span class="chip">${esc(s)}</span>`).join("")}</td>
      <td class="mono small">${g ? esc(g.branch || "") : `<span class="tert">no git</span>`}${g && g.worktrees > 1 ? ` <span class="chip" title="worktrees">${g.worktrees} wt</span>` : ""}</td>
      <td class="num ${g && g.dirty >= 30 ? "warnnum" : ""}">${g ? g.dirty || `<span class="tert">0</span>` : "—"}</td>
      <td class="num">${p.sessions || `<span class="tert">0</span>`}</td>
      <td class="num">${p._cost ? money(p._cost) : `<span class="tert">—</span>`}</td>
      <td>${g ? sparkline(g.commitsByDay) : ""}</td>
      <td class="small" title="${esc(p.lastActivity || "")}">${ago(p.lastActivity)}</td></tr>`;
  }).join("");
}

/* ---------- project drawer ---------- */
function openProject(name) {
  const p = INV.projects.find((x) => x.name === name); if (!p) return;
  const g = p.git, sess = INV.sessions.filter((s) => s.project === name);
  const ov = p;
  $("#drawerBody").innerHTML = `
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><h1>${esc(p.name)}</h1><button class="primary" data-ask="${esc(p.name)}" style="padding:4px 12px">Ask orchAgent about this</button><button class="ghost" data-launch="${esc(p.name)}">＋ Launch session here</button></div>
    <div class="muted">${famTag(p.family)} · <span class="mono small">${esc(p.path)}</span></div>
    ${p.summary ? `<p>${esc(p.summary)}</p>` : ""}
    <div>${p.stacks.map((s) => `<span class="chip">${esc(s)}</span>`).join("")}${p.hasClaudeMd ? `<span class="chip">CLAUDE.md</span>` : ""}${g && g.remote ? `<span class="chip">${esc(g.remote)}</span>` : ""}</div>
    <div class="kv">
      <div><b>${g ? esc(g.branch) : "—"}</b><span>branch · ${g ? g.branches : 0} local</span></div>
      <div><b>${g ? g.dirty : "—"}</b><span>uncommitted (${g ? g.untracked : 0} untracked)</span></div>
      <div><b>${p.sessions}</b><span>Claude sessions · ${money(p._cost)}</span></div>
      <div><b>${ago(p.lastActivity)}</b><span>last activity</span></div>
    </div>
    <h3>Orchestrator notes</h3>
    <div class="edit">
      <label>Priority</label><select id="ovPriority"><option value="">—</option>${[1, 2, 3, 4].map((n) => `<option ${ov.priority == n ? "selected" : ""}>${n}</option>`).join("")}</select>
      <label>Status</label><select id="ovStatus">${["", "active", "paused", "blocked", "shipped", "archived", "idea"].map((s) => `<option ${ov.status === s ? "selected" : ""}>${s}</option>`).join("")}</select>
      <label>Notes</label><textarea id="ovNotes" rows="2">${esc(ov.notes || "")}</textarea>
      <span></span><div><button class="ghost" id="ovSave">Save</button> <span class="muted small" id="ovMsg"></span></div>
    </div>
    ${g ? `<h3>Recent commits</h3>${g.recentCommits.map((c) => `<div class="commit"><span class="muted">${ago(c.date)}</span><span class="mono tert">${esc(c.hash)}</span><span>${esc(c.subject)}</span></div>`).join("") || `<p class="muted">No commits.</p>`}
      <div style="margin-top:8px">${sparkline(g.commitsByDay)} <span class="muted small">${g.commits90d} commits / 90d</span></div>` : ""}
    ${g && g.worktrees > 1 ? `<h3>Worktrees (${g.worktrees})</h3><div class="small mono" style="max-height:160px;overflow:auto">${g.worktreeList.map((w) => `<div>${esc(w.branch || "(detached)")} <span class="tert">${esc(w.path.replace(p.path, "."))}</span></div>`).join("")}</div>` : ""}
    ${p.plans.length ? `<h3>Plans & docs</h3>${p.plans.map((d) => planItem(p.name, d)).join("")}` : ""}
    <h3>Claude sessions (${sess.length})</h3>
    <div class="sesslist">${sess.map(sessCard).join("") || `<p class="muted">None.</p>`}</div>`;
  $("#drawer").hidden = false;
  $("#ovSave").onclick = async () => {
    await fetch("/api/overrides", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: name, priority: $("#ovPriority").value, status: $("#ovStatus").value, notes: $("#ovNotes").value }) });
    Object.assign(p, { priority: $("#ovPriority").value || null, status: $("#ovStatus").value || null, notes: $("#ovNotes").value || null });
    $("#ovMsg").textContent = "Saved."; renderProjects();
  };
}
$("#drawerClose").onclick = () => ($("#drawer").hidden = true);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#drawer").hidden = true; });

/* ---------- sessions ---------- */
function sessCard(s) {
  const tools = Object.entries(s.tools || {}).map(([k, v]) => `<span class="chip">${esc(k.replace(/^mcp__[^_]+__/, ""))} ${v}</span>`).join("");
  return `<div class="sess" id="s-${esc(s.id)}">
    <div class="top">${pill(s.state)}<span class="ttl">${esc(s.title)}</span>${s.managedBy ? `<span class="chip" title="directed by orchAgent">◆ team</span>` : ""}
      ${s.link ? `<a class="small" href="${esc(s.link)}" title="Open in Claude desktop">open ↗</a>` : ""}${sessControls(s)}</div>
    ${sessReqStatus(s)}
    <div class="meta"><span>${s.project ? `<a href="#" data-proj="${esc(s.project)}">${esc(s.project)}</a>` : esc(s.cwd || "")}</span>
      ${s.branch ? `<span class="mono">${esc(s.branch)}</span>` : ""}<span>${esc(s.model || "")}${s.effort ? ` · ${esc(s.effort)}` : ""}</span>
      <span>${s.userTurns ?? 0} prompts</span>${s.subagents ? `<span>${s.subagents} subagents</span>` : ""}
      ${s.cost != null ? `<span>${money(s.cost)}</span>` : ""}${s.linesAdded ? `<span>+${num(s.linesAdded)} / −${num(s.linesRemoved || 0)} lines</span>` : ""}
      <span title="${esc(s.lastActivityAt || "")}">last ${ago(s.lastActivityAt)}</span><span class="tert">started ${ago(s.createdAt)}</span></div>
    ${s.lastPrompt || s.lastAssistantText ? `<details><summary>Last exchange</summary>
      ${s.lastPrompt ? `<div class="small muted">You</div><div class="quote">${esc(s.lastPrompt)}</div>` : ""}
      ${s.lastAssistantText ? `<div class="small muted">Claude</div><div class="quote">${esc(s.lastAssistantText)}</div>` : ""}
      ${tools ? `<div>${tools}</div>` : ""}</details>` : ""}
  </div>`;
}
function filteredSessions() {
  const q = $("#sessSearch").value.toLowerCase(), pr = $("#sessProject").value, st = $("#sessState").value;
  let all = INV.sessions.concat($("#sessOther").checked ? INV.otherSessions : []);
  return all.filter((s) => (!pr || s.project === pr) && (!st || s.state === st) &&
    (!q || `${s.title} ${s.lastPrompt || ""} ${s.project || ""} ${s.cwd || ""}`.toLowerCase().includes(q)));
}
function renderSessions() {
  const list = filteredSessions();
  $("#sessCount").textContent = `${list.length} sessions`;
  $("#sessList").innerHTML = list.map(sessCard).join("") || `<div class="empty">No sessions match.</div>`;
  // timeline: last 45 days
  const span = 45 * 86400000, end = Date.now(), start = end - span;
  const rows = list.filter((s) => ts(s.lastActivityAt) > start).slice(0, 40);
  const pos = (t) => Math.max(0, Math.min(100, ((t - start) / span) * 100));
  const ticks = [...Array(10)].map((_, i) => start + (i * span) / 9);
  $("#timeline").innerHTML = rows.length ? `<div class="tl">${rows.map((s) => {
    const a = pos(ts(s.createdAt) || ts(s.lastActivityAt)), b = pos(ts(s.lastActivityAt));
    const fam = (INV.projects.find((p) => p.name === s.project) || {}).family;
    return `<div class="tlrow"><span class="n" data-sess="${esc(s.id)}" title="${esc(s.title)}">${esc(s.title)}</span><div class="tltrack">
      <div class="tlbar" style="left:${a}%;width:${Math.max(.6, b - a)}%;background:${famColor(fam)};${s.state === "archived" ? "opacity:.35" : ""}"
        data-tip="<b>${esc(s.title)}</b><br>${esc(s.project || s.cwd)}<br>${new Date(ts(s.createdAt)).toLocaleString()} → ${new Date(ts(s.lastActivityAt)).toLocaleString()}<br>${s.userTurns ?? 0} prompts · ${money(s.cost)}"></div></div></div>`;
  }).join("")}<div class="tlaxis"><span></span><div class="ticks">${ticks.map((t) => `<span style="left:${pos(t)}%">${new Date(t).toLocaleDateString(undefined, { month: "short", day: "numeric" })}</span>`).join("")}</div></div>
    <div class="legend">${[...new Set(rows.map((s) => (INV.projects.find((p) => p.name === s.project) || {}).family).filter(Boolean))].map(famTag).join(" ")}</div></div>`
    : `<div class="empty">No sessions in the last 45 days.</div>`;
}

/* ---------- plans ---------- */
function planItem(project, d) {
  const tot = d.done + d.todo, pct = tot ? Math.round((d.done / tot) * 100) : null;
  return `<div class="planitem ${ui.plan === project + "/" + d.path ? "on" : ""}" data-plan="${esc(project)}|${esc(d.path)}">
    <div class="pt">${esc(d.title)}</div>
    <div class="pp">${esc(project)} · ${esc(d.path)} · ${ago(d.mtime)}${tot ? ` · ${d.done}/${tot} done` : ""}</div>
    ${tot ? `<div class="prog" data-tip="${d.done} of ${tot} checklist items done (${pct}%)"><i style="width:${pct}%"></i></div>` : ""}</div>`;
}
function renderPlans() {
  const q = $("#planSearch").value.toLowerCase(), pr = $("#planProject").value, cl = $("#planChecklist").checked;
  const all = INV.projects.flatMap((p) => p.plans.map((d) => ({ p: p.name, d })))
    .filter(({ p, d }) => (!pr || p === pr) && (!cl || d.done + d.todo > 0) && (!q || `${p} ${d.title} ${d.path}`.toLowerCase().includes(q)))
    .sort((a, b) => ts(b.d.mtime) - ts(a.d.mtime));
  $("#planCount").textContent = `${all.length} docs`;
  $("#planList").innerHTML = all.map(({ p, d }) => planItem(p, d)).join("") || `<div class="empty">No plan documents found.</div>`;
}
async function openPlan(project, path) {
  ui.plan = project + "/" + path;
  switchTab("plans");
  $$(".planitem").forEach((el) => el.classList.toggle("on", el.dataset.plan === `${project}|${path}`));
  $("#planView").innerHTML = `<p class="muted">Loading…</p>`;
  const r = await fetch(`/api/doc?project=${encodeURIComponent(project)}&path=${encodeURIComponent(path)}`);
  const txt = r.ok ? await r.text() : "Could not load.";
  $("#planView").innerHTML = `<div class="muted small">${esc(project)} / ${esc(path)}</div><div class="md">${mdToHtml(txt)}</div>`;
  $("#drawer").hidden = true;
}

/* ---------- inbox ---------- */
const MSG_STATUS = {
  new: ["warning", "Queued for agent"], working: ["good", "Agent working"], answered: ["info", "Answered"],
  needs_approval: ["serious", "Needs your approval"], done: ["good", "Done"], failed: ["critical", "Failed"], interrupted: ["warning", "Interrupted"], stopped: ["info", "Stopped"],
};
let DISPATCHER = {}, inboxSig = "";
function msgPill(st) {
  const [sev, label] = MSG_STATUS[st] || ["info", st];
  return `<span class="pill ${st === "working" ? "st-working" : ""}"><span class="${st === "working" ? "dot" : "sev " + sev}" style="${st === "working" ? "" : "width:8px;height:8px;margin:0"}"></span>${label}</span>`;
}
function renderInbox(force = false) {
  const sig = JSON.stringify(INBOX) + JSON.stringify(DISPATCHER.running || []) + ui.threadFilter;
  const typing = [...document.querySelectorAll(".msg textarea")].some((t) => t.value.trim() || t === document.activeElement);
  if (!force && (sig === inboxSig || typing)) { renderDispatcher(); return; }
  inboxSig = sig;
  const open = INBOX.filter((m) => ["new", "working", "needs_approval", "answered"].includes(m.status)).length;
  const needs = INBOX.filter((m) => m.status === "needs_approval").length;
  $("#inboxBadge").hidden = !open; $("#inboxBadge").textContent = needs ? `${needs}!` : open;
  renderThreadFilter();
  const tf = ui.threadFilter;
  $("#inboxList").innerHTML = INBOX.filter((m) => !tf || (tf === "!approval" ? m.status === "needs_approval" : tf === "!general" ? !msgProjects(m).length : msgProjects(m).includes(tf))).sort((a, b) => ts(lastTs(b)) - ts(lastTs(a))).map((m) => {
    const busy = m.status === "working" || m.status === "new";
    return `<div class="msg ${m.status === "needs_approval" ? "attn-msg" : ""}" data-mid="${esc(m.id)}">
    <div class="h">${msgPill(m.status)}<span>${ago(m.ts)}</span>${msgProjects(m).length ? msgProjects(m).map((p) => `<a href="#" class="fam" data-proj="${esc(p)}"><i style="background:${famColor(projFamily(p))}"></i>${esc(p)}</a>`).join(" ") : `<span class="tert">general</span>`}
      ${m.cost ? `<span class="tert">${money(m.cost)} agent spend</span>` : ""}</div>
    <div class="turn me"><div class="who">You</div><div class="b">${esc(m.text)}</div></div>
    ${(m.replies || []).map((r) => r.from === "agent"
      ? `<div class="turn agent"><div class="who">${r.by === "orchAgent" ? "◆ orchAgent" : "fallback agent"} · ${ago(r.ts)}${r.mode === "approved" ? ' · <span class="chip">approved run</span>' : ""}${r.cost != null ? ` · <span class="tert">${money(r.cost)} · ${r.tools ?? 0} tool calls</span>` : ""}</div><div class="md">${mdToHtml(r.text)}</div></div>`
      : `<div class="turn me"><div class="who">You · ${ago(r.ts)}${r.approval ? ' · <span class="chip">approval</span>' : ""}</div><div class="b">${esc(r.text)}</div></div>`).join("")}
    ${m.status === "working" && m.progress ? `<div class="progress"><span class="spinner"></span><span>${esc(m.progress.text)}</span><span class="tert">${m.progress.tools || 0} tool calls · ${esc(m.progress.mode || "")} · ${ago(m.progress.ts)}</span></div>` : ""}
    ${m.status === "new" ? `<div class="progress"><span class="spinner"></span><span class="muted">Waiting for a free agent slot…</span></div>` : ""}
    <div class="actions">
      ${!busy ? `<textarea rows="1" placeholder="Reply in this thread…"></textarea><button class="ghost" data-act="reply">Reply</button>` : ""}
      ${m.status === "needs_approval" ? `<button class="primary" data-act="approve" title="Resume this thread in auto permission mode to carry out the proposed plan">Approve plan</button>` : ""}
      ${busy ? `<button class="ghost danger" data-act="stop" ${m.stopRequested ? "disabled" : ""}>${m.stopRequested ? "Stopping…" : m.status === "new" ? "Cancel" : "■ Stop agent"}</button>` : ""}
      ${["failed", "interrupted", "stopped"].includes(m.status) ? `<button class="ghost" data-act="retry">Retry</button>` : ""}
      ${!busy && m.status !== "done" ? `<button class="ghost" data-act="done">Mark done</button>` : ""}
    </div>
  </div>`;
  }).join("") || `<div class="empty">No messages yet.</div>`;
  renderDispatcher();
}
const lastTs = (m) => ((m.replies || []).slice(-1)[0] || m).ts;
function renderDispatcher() {
  const d = DISPATCHER, alive = d.heartbeat && Date.now() - ts(d.heartbeat) < 15000;
  $("#dispatcherInfo").innerHTML = alive
    ? (relayAlive() ? `<span class="pill st-working"><span class="dot"></span>orchAgent online: it answers here</span>` : `<span class="pill"><span class="sev warning" style="width:8px;height:8px;margin:0"></span>orchAgent offline: fallback agent answers${(d.running || []).length ? ` (${(d.running || []).length} running)` : ""}</span>`)
    : `<span class="pill"><span class="sev critical" style="width:8px;height:8px;margin:0"></span>orchAgent and the fallback are both offline</span> <span class="tert">messages queue until one is back</span>`;
}
async function inboxAction(mid, act, text) {
  if (act === "stop" && !confirm("Stop this agent now? Work in progress is lost.")) return;
  const path = act === "retry" || act === "done" ? "status" : act;
  const body = act === "retry" ? { status: "new" } : act === "done" ? { status: "done" } : { text };
  const r = await fetch(`/api/inbox/${mid}/${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) alert((await r.json()).error || "failed");
  await pollInbox(true);
}
async function pollInbox(force = false) {
  [INBOX, DISPATCHER] = await Promise.all([fetch("/api/inbox").then((r) => r.json()), fetch("/api/dispatcher").then((r) => r.json()).catch(() => ({}))]);
  const before = JSON.stringify(SREQ);
  await loadRequests();
  renderInbox(force);
  if ($("#tab-overview").classList.contains("on") && INV) renderOverview();
  if (before !== JSON.stringify(SREQ) && $("#tab-sessions").classList.contains("on") && INV) renderSessions();
}
$("#inboxList").addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]"); if (!b) return;
  const msg = b.closest(".msg"), ta = msg.querySelector("textarea");
  if (b.dataset.act === "reply" && !(ta && ta.value.trim())) return ta && ta.focus();
  if (ta) ta.value = ta.value; // keep
  inboxAction(msg.dataset.mid, b.dataset.act, ta ? ta.value.trim() : "").then(() => { if (ta) ta.value = ""; });
});
$("#msgSend").onclick = async () => {
  const text = $("#msgText").value.trim(); if (!text) return;
  await fetch("/api/inbox", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text, projects: PICK }) });
  rememberPicks(PICK);
  $("#msgText").value = ""; setPick([]);
  await pollInbox(true);
};
$("#msgText").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) $("#msgSend").click(); });
setInterval(() => { if (!document.hidden) pollInbox(); }, 3000);


/* ---------- project picker (Inbox) ---------- */
let PICK = [];
const msgProjects = (m) => m.projects || (m.project ? [m.project] : []);
const projFamily = (name) => ((INV && INV.projects.find((p) => p.name === name)) || {}).family;
const recentPicks = () => JSON.parse(localStorage.getItem("orch-recent-projects") || "[]");
function rememberPicks(names) {
  const r = [...names, ...recentPicks().filter((n) => !names.includes(n))].slice(0, 12);
  localStorage.setItem("orch-recent-projects", JSON.stringify(r));
}
function setPick(names) { PICK = [...new Set(names)]; renderPicker(); }
function togglePick(name) { setPick(PICK.includes(name) ? PICK.filter((n) => n !== name) : [...PICK, name]); }
function projMeta(p) {
  return [p.liveSessions ? `${p.liveSessions} live` : null, ago(p.lastActivity), p.sessions ? `${p.sessions} sessions` : null,
    p.git && p.git.dirty ? `${p.git.dirty} uncommitted` : null].filter(Boolean).join(" · ");
}
// Most useful first: live sessions, then recently picked, then most recent activity.
function rankedProjects() {
  const rec = recentPicks();
  return [...INV.projects].sort((a, b) => (b.liveSessions > 0) - (a.liveSessions > 0)
    || ((rec.indexOf(a.name) + 1 || 99) - (rec.indexOf(b.name) + 1 || 99))
    || ts(b.lastActivity) - ts(a.lastActivity));
}
function renderPicker() {
  $("#pickChips").innerHTML = PICK.map((n) => `<span class="pchip"><i style="background:${famColor(projFamily(n))}"></i>${esc(n)}<button data-unpick="${esc(n)}" title="Remove ${esc(n)}" aria-label="Remove ${esc(n)}">×</button></span>`).join("");
  $("#pickInput").placeholder = PICK.length ? "Add another…" : "Which project? Type to search, or leave empty for general";
  if (!INV) return;
  const quick = rankedProjects().filter((p) => days(p.lastActivity) <= 30 || p.liveSessions).slice(0, 8);
  $("#quickPicks").innerHTML = `<span class="lbl">Suggested:</span>` + quick.map((p) => `<button class="qp ${PICK.includes(p.name) ? "on" : ""}" data-qp="${esc(p.name)}" data-tip="${esc(projMeta(p))}">
    ${p.liveSessions ? `<span class="live"></span>` : `<i style="background:${famColor(p.family)}"></i>`}${esc(p.name)}</button>`).join("");
}
function scoreMatch(q, p) {
  if (!q) return 1;
  const n = p.name.toLowerCase(), i = n.indexOf(q);
  if (i === 0) return 300; if (i > 0) return 200 - i;
  let j = 0; for (const ch of n) if (ch === q[j]) j++;
  if (j === q.length) return 50;
  if (`${p.family} ${p.summary || ""} ${p.stacks.join(" ")}`.toLowerCase().includes(q)) return 10;
  return 0;
}
const hl = (name, q) => { const i = q ? name.toLowerCase().indexOf(q) : -1; return i < 0 ? esc(name) : esc(name.slice(0, i)) + `<mark>${esc(name.slice(i, i + q.length))}</mark>` + esc(name.slice(i + q.length)); };
const menu = { open: false, mode: "picker", q: "", items: [], act: 0, anchor: null };
function openMenu(mode, q, anchor) {
  Object.assign(menu, { open: true, mode, q: q.toLowerCase(), anchor, act: 0 });
  const ranked = rankedProjects();
  let groups;
  if (!menu.q) {
    const live = ranked.filter((p) => p.liveSessions), rec = recentPicks();
    const recent = ranked.filter((p) => !p.liveSessions && (rec.includes(p.name) || days(p.lastActivity) <= 14));
    const rest = ranked.filter((p) => !live.includes(p) && !recent.includes(p));
    groups = [["Live sessions", live], ["Recent", recent], ["Everything else", rest]];
  } else {
    groups = [["Matches", ranked.map((p) => [scoreMatch(menu.q, p), p]).filter(([s]) => s > 0).sort((a, b) => b[0] - a[0]).slice(0, 14).map(([, p]) => p)]];
  }
  menu.items = groups.flatMap(([, ps]) => ps);
  let h = "", k = 0;
  for (const [g, ps] of groups) {
    if (!ps.length) continue;
    h += `<div class="grp">${g}</div>`;
    for (const p of ps) {
      h += `<div class="opt ${PICK.includes(p.name) ? "sel" : ""}" role="option" data-k="${k++}" data-name="${esc(p.name)}">
        <i style="background:${famColor(p.family)}"></i><span class="nm">${hl(p.name, menu.q)}</span><span class="mt">${p.liveSessions ? `<span class="pill st-working" style="padding:0 6px"><span class="dot"></span>live</span>` : ago(p.lastActivity)}</span>
        <span class="sub">${esc(p.family)}${p.git && p.git.branch ? ` · ${esc(p.git.branch)}` : ""}${p.sessions ? ` · ${p.sessions} sessions` : ""}${p.git && p.git.dirty ? ` · ${p.git.dirty} uncommitted` : ""}</span></div>`;
    }
  }
  if (!menu.items.length) h = `<div class="grp">No project matches “${esc(q)}”</div>`;
  h += `<div class="hint">↑↓ to move · Enter to ${mode === "mention" ? "tag" : "add"} · Esc to close${mode === "picker" ? " · Backspace removes the last one" : ""}</div>`;
  const el = $("#pickMenu"); el.innerHTML = h; el.hidden = false;
  const r = anchor.getBoundingClientRect();
  el.style.left = Math.min(r.left, innerWidth - 470) + "px";
  const below = innerHeight - r.bottom > 260;
  el.style.top = below ? r.bottom + 4 + "px" : ""; el.style.bottom = below ? "" : innerHeight - r.top + 4 + "px";
  $("#pickInput").setAttribute("aria-expanded", "true");
  highlight();
}
function closeMenu() { menu.open = false; $("#pickMenu").hidden = true; $("#pickInput").setAttribute("aria-expanded", "false"); }
function highlight() {
  $$("#pickMenu .opt").forEach((o) => o.classList.toggle("act", +o.dataset.k === menu.act));
  const a = $(`#pickMenu .opt[data-k="${menu.act}"]`); a && a.scrollIntoView({ block: "nearest" });
}
function choose(name) {
  if (menu.mode === "mention") {
    const ta = $("#msgText"), pos = ta.selectionStart, before = ta.value.slice(0, pos).replace(/@([\w.\/()-]*)$/, `@${name} `);
    ta.value = before + ta.value.slice(pos); ta.selectionStart = ta.selectionEnd = before.length;
    if (!PICK.includes(name)) setPick([...PICK, name]);
    closeMenu(); ta.focus();
  } else {
    togglePick(name); $("#pickInput").value = ""; openMenu("picker", "", $("#pickBox")); $("#pickInput").focus();
  }
}
function menuKeys(e) {
  if (!menu.open) return false;
  if (e.key === "ArrowDown") menu.act = Math.min(menu.items.length - 1, menu.act + 1);
  else if (e.key === "ArrowUp") menu.act = Math.max(0, menu.act - 1);
  else if ((e.key === "Enter" && !e.ctrlKey && !e.metaKey) || e.key === "Tab") { if (!menu.items[menu.act]) return false; choose(menu.items[menu.act].name); }
  else if (e.key === "Escape") closeMenu();
  else return false;
  e.preventDefault(); highlight(); return true;
}
$("#pickBox").addEventListener("click", (e) => { if (!e.target.closest("[data-unpick]")) $("#pickInput").focus(); });
$("#pickInput").addEventListener("focus", () => openMenu("picker", $("#pickInput").value, $("#pickBox")));
$("#pickInput").addEventListener("input", () => openMenu("picker", $("#pickInput").value, $("#pickBox")));
$("#pickInput").addEventListener("keydown", (e) => {
  if (menuKeys(e)) return;
  if (e.key === "Backspace" && !$("#pickInput").value && PICK.length) { setPick(PICK.slice(0, -1)); openMenu("picker", "", $("#pickBox")); }
});
$("#msgText").addEventListener("keydown", (e) => { if (menu.open && menu.mode === "mention") menuKeys(e); });
$("#msgText").addEventListener("input", () => {
  const ta = $("#msgText"), m = ta.value.slice(0, ta.selectionStart).match(/(^|\s)@([\w.\/()-]*)$/);
  if (m) openMenu("mention", m[2], ta); else if (menu.mode === "mention") closeMenu();
});
$("#pickMenu").addEventListener("mousedown", (e) => { const o = e.target.closest(".opt"); if (o) { e.preventDefault(); choose(o.dataset.name); } });
$("#pickMenu").addEventListener("mousemove", (e) => { const o = e.target.closest(".opt"); if (o && +o.dataset.k !== menu.act) { menu.act = +o.dataset.k; highlight(); } });
document.addEventListener("mousedown", (e) => { if (menu.open && !e.target.closest("#pickMenu, #pickBox, #msgText")) closeMenu(); });
$("#picker").addEventListener("click", (e) => {
  const u = e.target.closest("[data-unpick]"); if (u) { e.stopPropagation(); togglePick(u.dataset.unpick); return; }
  const q = e.target.closest("[data-qp]"); if (q) togglePick(q.dataset.qp);
});
function renderThreadFilter() {
  const counts = {};
  INBOX.forEach((m) => (msgProjects(m).length ? msgProjects(m) : ["!general"]).forEach((p) => (counts[p] = (counts[p] || 0) + 1)));
  const appr = INBOX.filter((m) => m.status === "needs_approval").length;
  const btn = (v, label) => `<button data-tf="${esc(v)}" class="${ui.threadFilter === v ? "on" : ""}">${label}</button>`;
  $("#threadFilter").innerHTML = INBOX.length < 2 ? "" : btn("", `All ${INBOX.length}`) + (appr ? btn("!approval", `Needs approval ${appr}`) : "") +
    Object.entries(counts).sort((a, b) => b[1] - a[1]).map(([p, n]) => btn(p, p === "!general" ? `General ${n}` : `<span class="fam"><i style="background:${famColor(projFamily(p))}"></i>${esc(p)}</span> ${n}`)).join("");
}
$("#threadFilter").addEventListener("click", (e) => { const b = e.target.closest("[data-tf]"); if (b) { ui.threadFilter = b.dataset.tf; renderInbox(true); } });
function askAbout(name) {
  $("#drawer").hidden = true; switchTab("inbox"); setPick([name]); $("#msgText").focus();
}


/* ---------- desktop session requests (pause & report / message) ---------- */
const isDesktop = (s) => s && String(s.id).startsWith("local_") && s.id !== (INV && INV.masterId) && !s.archived;
async function loadRequests() {
  [SREQ, RELAY] = await Promise.all([fetch("/api/session-requests").then((r) => r.json()).catch(() => []), fetch("/api/relay").then((r) => r.json()).catch(() => ({}))]);
}
const relayAlive = () => RELAY.heartbeat && Date.now() - ts(RELAY.heartbeat) < 90000;
function lastReq(s) { return [...SREQ].reverse().find((r) => r.sessionId === s.id && r.status !== "cancelled"); }
function sessControls(s) {
  if (!isDesktop(s)) return "";
  const r = lastReq(s), queued = r && r.status === "queued";
  return `<span class="sctl" onclick="event.stopPropagation()">
    <button class="ghost small" data-sreq="pause_report" data-sid="${esc(s.id)}" ${queued ? "disabled" : ""} title="Ask this session to stop at the next safe point and reply with a status report">⏸ Pause &amp; report</button>
    <button class="ghost small" data-smsg="${esc(s.id)}" title="Send this session a message">✉ Message</button></span>`;
}
function sessReqStatus(s) {
  const r = lastReq(s); if (!r || !isDesktop(s)) return "";
  const what = r.kind === "pause_report" ? "Pause & report" : "Message";
  let line;
  if (r.status === "queued") line = `⏳ ${what} queued ${ago(r.ts)} · ${relayAlive() ? "delivering…" : "waits until the orchAgent session is open"} <a href="#" data-scancel="${esc(r.id)}">cancel</a>`;
  else if (r.status === "delivered") {
    const replied = ts(s.lastActivityAt) > ts(r.deliveredAt) + 5000 && s.lastAssistantText;
    line = `✓ ${what} delivered ${ago(r.deliveredAt)} (${esc(r.delivery || "")})${replied ? ` · <b>reply below</b>` : " · waiting for its reply"}`;
    if (r.sentText) line += `<details class="sent"><summary>What orchAgent sent</summary><pre>${esc(r.sentText)}</pre></details>`;
  } else line = `⚠ ${what} not delivered: ${esc(r.error || r.status)}`;
  return `<div class="sreq" onclick="event.stopPropagation()">${line}</div>`;
}
async function sendSessionRequest(sid, kind, text) {
  const r = await fetch("/api/session-requests", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ sessionId: sid, kind, text }) });
  if (!r.ok) alert((await r.json()).error || "failed");
  await loadRequests(); renderOverview(); renderSessions();
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-sreq]");
  if (b) { e.preventDefault(); e.stopPropagation(); return sendSessionRequest(b.dataset.sid, b.dataset.sreq, ""); }
  const m = e.target.closest("[data-smsg]");
  if (m) {
    e.preventDefault(); e.stopPropagation();
    const s = INV.sessions.concat(INV.otherSessions).find((x) => x.id === m.dataset.smsg);
    const text = prompt(`Message to “${s ? s.title : "session"}”. It arrives in that session as a new turn, marked as coming from orchAgent.`);
    if (text && text.trim()) sendSessionRequest(m.dataset.smsg, "message", text.trim());
    return;
  }
  const c = e.target.closest("[data-scancel]");
  if (c) { e.preventDefault(); e.stopPropagation(); await fetch(`/api/session-requests/${c.dataset.scancel}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }); await loadRequests(); renderOverview(); renderSessions(); }
}, true);


/* ---------- managed sessions + launcher ---------- */
let MANAGED = [];
const ORCH_STATE = { working: ["good", "Working"], done: ["info", "Done"], blocked: ["serious", "Blocked: needs you"] };
async function loadManaged() { MANAGED = await fetch("/api/managed").then((r) => r.json()).catch(() => []); }
function managedState(e) {
  const lv = e.live || {}, a = e.agent || {};
  if (e.status === "stopped" || (e.kind === "tmux" && !e.running)) return "idle";
  if (lv.state === "needs_input") return "needs_input";
  if (lv.state === "busy" || a.status === "busy") return "working";
  if (lv.state === "ended" || (!a.pid && e.kind === "background")) return "idle";
  return "open";
}
const ownsProcess = (e) => e.kind === "background" || e.kind === "tmux"; // orchAgent started it and can stop it
function renderManaged() {
  const el = $("#managedGrid"); if (!el) return;
  $("#managedCard").hidden = !MANAGED.length && !SREQ.some((r) => r.kind === "launch_desktop" && r.status === "queued");
  const pendingDesk = SREQ.filter((r) => r.kind === "launch_desktop" && r.status === "queued").map((r) => `<div class="livecard mcard">
      <div class="row"><span class="pill"><span class="spinner"></span>Desktop launch queued</span><span class="muted small">${ago(r.ts)}</span></div>
      <div class="title">${esc(r.title)}</div><div class="muted small">${esc(r.project)} · ${relayAlive() ? "the master session is launching it…" : "waits until the orchAgent master session is open"}</div>
      <div class="btns"><button class="ghost small" data-scancel="${esc(r.id)}">Cancel</button></div></div>`).join("");
  el.innerHTML = pendingDesk + MANAGED.map((e) => {
    const st = managedState(e), lv = e.live || {}, os = lv.orchState && ORCH_STATE[lv.orchState];
    const fam = projFamily(e.project);
    return `<div class="livecard mcard" data-mkey="${esc(e.key)}">
      <div class="row">${pill(st)}<span class="muted small">${["background", "tmux", "desktop"].includes(e.kind) ? e.kind : "joined"} · ${ago(lv.updatedAt || e.createdAt)}</span></div>
      <div class="title">${esc(e.name)}</div>
      <div class="muted small"><a href="#" class="fam" data-proj="${esc(e.project || "")}"><i style="background:${famColor(fam)}"></i>${esc(e.project || e.cwd)}</a> · ${esc(e.permission || "")}${e.autoOff ? ` · <b>auto mode isn't active: the master decides its calls</b>` : ""}${e.model ? ` · ${esc(e.model)}` : ""}${e.pendingMail ? ` · <b>${e.pendingMail} message${e.pendingMail > 1 ? "s" : ""} queued</b>` : ""}</div>
      ${lv.tool && st === "working" ? `<div class="snip">⚙ ${esc(lv.tool)}</div>` : ""}
      ${lv.needs && st === "needs_input" ? `<div class="snip">⏳ ${esc(lv.needs)}</div>` : ""}
      ${lv.orchStatus ? `<div class="orch"><span class="sev ${os ? os[0] : "info"}" style="width:8px;height:8px;display:inline-block;margin-right:6px"></span><b>${os ? os[1] : "Status"}</b> · ${esc(lv.orchStatus)} <span class="tert">${ago(lv.orchStatusAt)}</span></div>` : `<div class="snip tert">No report yet${e.prompt ? `. Task: ${esc(e.prompt.slice(0, 140))}` : ""}</div>`}
      <div class="btns">
        ${e.rcUrl ? `<a class="rc" href="${esc(e.rcUrl)}" target="_blank" rel="noopener">📱 Remote Control ↗</a>` : e.rcPending ? `<span class="pill"><span class="spinner"></span>getting Remote Control link…</span>` : ""}
        ${e.link ? `<a class="rc" href="${esc(e.link)}">Open in app ↗</a>` : ""}
        ${e.status !== "stopped" ? `<button class="ghost small" data-mact="message" data-key="${esc(e.key)}">✉ Message</button>
        <button class="ghost small" data-mact="pause_report" data-key="${esc(e.key)}">⏸ Pause &amp; report</button>` : ""}
        ${e.kind === "tmux" ? `<code>orchagent attach ${esc(e.key)}</code>` : ""}
        ${ownsProcess(e) && e.status !== "stopped" ? `<button class="ghost small danger" data-mact="stop" data-key="${esc(e.key)}">■ Stop</button>` : ""}
        ${e.status === "stopped" || st === "idle" ? `<button class="ghost small" data-mact="forget" data-key="${esc(e.key)}">Remove</button>` : ""}
      </div></div>`;
  }).join("");
}
async function managedAction(key, act) {
  const e = MANAGED.find((x) => x.key === key);
  let body = {};
  if (act === "message") {
    const text = prompt(`Message to “${e.name}”. ${e.kind === "background" ? "A busy session gets it when its current turn ends; an idle one is resumed with it." : e.kind === "tmux" ? "A busy session gets it when its current turn ends; an idle one right away, unless someone is attached to it." : "It's delivered at the next turn boundary."}`);
    if (!text || !text.trim()) return; body = { text: text.trim(), kind: "message" };
  }
  if (act === "pause_report") body = { kind: "pause_report" };
  if (act === "stop" && !confirm(`Stop “${e.name}”? Its conversation is kept and can be resumed.`)) return;
  // desktop sessions are reached through the master session's relay
  if (e.kind === "desktop" && (act === "message" || act === "pause_report")) {
    return sendSessionRequest(e.desktopId, act === "pause_report" ? "pause_report" : "message", body.text || "");
  }
  const r = await fetch(`/api/managed/${key}/${act === "pause_report" ? "message" : act}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const out = await r.json();
  if (!r.ok) alert(out.error || "failed"); else if (out.delivery) flash(`Delivery: ${out.delivery}`);
  await loadManaged(); renderManaged();
}
function flash(msg) { const t = $("#tip"); t.innerHTML = esc(msg); t.hidden = false; t.style.left = "50%"; t.style.top = "64px"; setTimeout(() => (t.hidden = true), 3500); }
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-mact]");
  if (b) { e.preventDefault(); e.stopPropagation(); managedAction(b.dataset.key, b.dataset.mact); }
  const l = e.target.closest("[data-launch]");
  if (l) { e.preventDefault(); e.stopPropagation(); openLaunch(l.dataset.launch); }
}, true);
function openLaunch(project) {
  const sel = $("#lProject");
  sel.innerHTML = rankedProjects().map((p) => `<option value="${esc(p.name)}">${esc(p.name)}${p.liveSessions ? " ● live" : ""} · ${ago(p.lastActivity)}</option>`).join("");
  if (project) sel.value = project;
  $("#lMsg").textContent = ""; $("#lGo").disabled = false;
  $("#drawer").hidden = true; $("#launchModal").hidden = false; $("#lPrompt").focus();
}
$("#launchBtn").onclick = () => openLaunch(PICK[0]);
$("#launchClose").onclick = () => ($("#launchModal").hidden = true);
$("#launchModal").addEventListener("mousedown", (e) => { if (e.target.id === "launchModal") $("#launchModal").hidden = true; });
$("#lGo").onclick = async () => {
  const body = { project: $("#lProject").value, name: $("#lName").value.trim(), prompt: $("#lPrompt").value.trim(),
    type: document.querySelector('input[name="lType"]:checked').value, permission: $("#lPerm").value, model: $("#lModel").value || null };
  if (!body.prompt) return $("#lPrompt").focus();
  $("#lGo").disabled = true; $("#lMsg").textContent = body.type === "desktop" ? "Queuing for the master session…" : "Starting the session…";
  const r = await fetch("/api/launch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const out = await r.json();
  if (!r.ok) { $("#lMsg").textContent = "⚠ " + (out.error || "failed"); $("#lGo").disabled = false; return; }
  $("#lMsg").textContent = out.queued ? "Queued. The orchAgent master session will launch it." : `Started (${out.id || out.key}).${out.rc ? " The Remote Control link appears on its card in a few seconds." : ""}`;
  $("#lPrompt").value = ""; $("#lName").value = "";
  await loadRequests(); await loadManaged(); renderManaged(); switchTab("overview");
  setTimeout(() => ($("#launchModal").hidden = true), 1600);
};
setInterval(async () => { if (!document.hidden && $("#tab-overview").classList.contains("on")) { await loadManaged(); renderManaged(); } }, 5000);


/* ---------- orchAgent master, team, comms ---------- */
const sessById = (id) => INV && INV.sessions.concat(INV.otherSessions).find((s) => s.id === id);
function renderMaster() {
  const m = INV.master, el = $("#masterCard");
  if (!m) { el.innerHTML = `<div class="muted">No master session configured (data/master.json).</div>`; return; }
  const team = INV.sessions.concat(INV.otherSessions).filter((s) => s.managedBy === INV.masterId);
  const busy = team.filter((s) => s.state === "working").length, waiting = team.filter((s) => s.state === "needs_input").length;
  const relayOn = relayAlive();
  const out = INV.comms.filter((c) => c.from === INV.masterId), inn = INV.comms.filter((c) => c.to === INV.masterId);
  const pendingInbox = INBOX.filter((x) => x.status === "new").length;
  el.innerHTML = `<div class="badge-m">◆</div>
    <div><h1>orchAgent ${pill(m.state)} ${m.state === "needs_input" ? `<span class="pill" style="border-color:var(--warning)">waiting for you</span>` : ""}</h1>
      <div class="muted small">master session · ${esc(m.model || "")} · last active ${ago(m.lastActivityAt)} · ${m.userTurns ?? 0} turns${m.cost ? ` · ${money(m.cost)}` : ""}</div>
      ${m.lastAssistantText ? `<div class="said">${esc(m.lastAssistantText)}</div>` : ""}
      <div class="stats"><span><b>${team.length}</b> in team</span><span><b>${busy}</b> working</span><span><b>${waiting}</b> need input</span><span><b>${out.length}</b> sent</span><span><b>${inn.length}</b> received</span><span><b>${pendingInbox}</b> inbox waiting</span></div></div>
    <div class="side">${m.link ? `<a class="rc" href="${esc(m.link)}">Open orchAgent ↗</a>` : ""}
      <span class="pill"><span class="${relayOn ? "dot" : "sev critical"}" style="${relayOn ? "background:var(--good)" : "width:8px;height:8px;margin:0"}"></span>${relayOn ? "relay online: inbox and buttons go to orchAgent" : "relay offline: fallback agent answers the inbox"}</span></div>`;
}
function renderTeam() {
  const team = INV.sessions.concat(INV.otherSessions).filter((s) => s.managedBy === INV.masterId)
    .sort((a, b) => ts(b.lastActivityAt) - ts(a.lastActivityAt));
  $("#teamGrid").innerHTML = team.map((s) => {
    const t = s.team || {};
    return `<div class="tm" data-sess="${esc(s.id)}">
      <div class="row"><span class="nm">${esc(s.title)}</span>${pill(s.state)}</div>
      <div class="muted small">${esc(s.project || s.cwd)}${s.branch ? ` · <span class="mono">${esc(s.branch)}</span>` : ""} · ${t.fromMaster || 0}↓ ${t.toMaster || 0}↑ · active ${ago(s.lastActivityAt)}${s.nowTool && s.state === "working" ? ` · ⚙ ${esc(s.nowTool)}` : ""}</div>
      <div class="ex">${t.lastFromMaster ? `<span title="orchAgent → session">↓</span><span>${ago(t.lastFromMaster.ts)}: ${esc(t.lastFromMaster.text.replace(/\s+/g, " ").slice(0, 160))}</span>` : ""}
        ${t.lastToMaster ? `<span title="session → orchAgent">↑</span><span>${ago(t.lastToMaster.ts)}: ${esc(t.lastToMaster.text.replace(/\s+/g, " ").slice(0, 160))}</span>` : ""}</div>
      <div style="margin-top:6px;display:flex;gap:6px">${sessControls(s)}</div>${sessReqStatus(s)}</div>`;
  }).join("") || `<div class="empty">orchAgent hasn't messaged any sessions yet.</div>`;
}
function renderComms(force) {
  const mode = ui.comms || "team";
  const sig = INV.generatedAt + mode;
  if (!force && ui.commsSig === sig) return;  // keep expanded messages open between polls
  ui.commsSig = sig;
  const list = INV.comms.filter((c) => mode === "all" || c.from === INV.masterId || c.to === INV.masterId).slice(0, 80);
  $("#commsFeed").innerHTML = list.map((c) => {
    const out = c.from === INV.masterId;
    return `<div class="cm ${out ? "out" : ""}"><div class="h"><b>${esc(c.fromName || c.from)}</b> → <b>${esc(c.toName || c.to)}</b><span class="tert">${ago(c.ts)}</span>
      ${(out ? c.toProject : c.fromProject) ? `<span class="chip">${esc(out ? c.toProject : c.fromProject)}</span>` : ""}</div>
      <div class="t">${esc(c.text)}</div></div>`;
  }).join("") || `<div class="empty">No cross-session messages yet.</div>`;
}
$("#commsFilter").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; ui.comms = b.dataset.c; $$("#commsFilter button").forEach((x) => x.classList.toggle("on", x === b)); renderComms(true); };
$("#commsFeed").addEventListener("click", (e) => { const c = e.target.closest(".cm"); if (c) c.classList.toggle("open"); });

/* ---------- tiny markdown ---------- */
function mdToHtml(src) {
  const lines = String(src).replace(/\r/g, "").split("\n");
  let out = "", inCode = false, list = null, para = [];
  const inline = (s) => esc(s).replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  const flushP = () => { if (para.length) { out += `<p>${inline(para.join(" "))}</p>`; para = []; } };
  const closeL = () => { if (list) { out += `</${list}>`; list = null; } };
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (l.startsWith("```")) { flushP(); closeL(); out += inCode ? "</code></pre>" : "<pre><code>"; inCode = !inCode; continue; }
    if (inCode) { out += esc(l) + "\n"; continue; }
    let m;
    if ((m = l.match(/^(#{1,6})\s+(.*)/))) { flushP(); closeL(); const n = Math.min(m[1].length, 4); out += `<h${n}>${inline(m[2])}</h${n}>`; continue; }
    if (/^\s*\|.*\|\s*$/.test(l)) {
      flushP(); closeL(); const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]); i--;
      out += "<table>" + rows.filter((r) => !/^\s*\|[\s:|-]+\|\s*$/.test(r)).map((r, ri) => `<tr>${r.trim().slice(1, -1).split("|").map((c) => `<${ri ? "td" : "th"}>${inline(c.trim())}</${ri ? "td" : "th"}>`).join("")}</tr>`).join("") + "</table>";
      continue;
    }
    if ((m = l.match(/^\s*[-*+]\s+\[([ xX])\]\s+(.*)/))) { flushP(); if (list !== "ul") { closeL(); out += "<ul>"; list = "ul"; } out += `<li class="task">${m[1] === " " ? "☐" : "☑"} ${inline(m[2])}</li>`; continue; }
    if ((m = l.match(/^\s*[-*+]\s+(.*)/))) { flushP(); if (list !== "ul") { closeL(); out += "<ul>"; list = "ul"; } out += `<li>${inline(m[1])}</li>`; continue; }
    if ((m = l.match(/^\s*\d+[.)]\s+(.*)/))) { flushP(); if (list !== "ol") { closeL(); out += "<ol>"; list = "ol"; } out += `<li>${inline(m[1])}</li>`; continue; }
    if (l.startsWith(">")) { flushP(); closeL(); out += `<blockquote>${inline(l.replace(/^>\s?/, ""))}</blockquote>`; continue; }
    if (/^\s*(---|\*\*\*)\s*$/.test(l)) { flushP(); closeL(); out += "<hr>"; continue; }
    if (!l.trim()) { flushP(); closeL(); continue; }
    closeL(); para.push(l.trim());
  }
  flushP(); closeL(); if (inCode) out += "</code></pre>";
  return out;
}

/* ---------- wiring ---------- */
function switchTab(t) {
  $$("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === t));
  $$(".tab").forEach((s) => s.classList.toggle("on", s.id === "tab-" + t));
  history.replaceState(null, "", "#" + t);
}
$("#tabs").onclick = (e) => { const b = e.target.closest("button"); if (b) switchTab(b.dataset.tab); };
document.addEventListener("click", (e) => {
  const st = e.target.closest("[data-stopagent]");
  if (st) { e.stopPropagation(); inboxAction(st.dataset.stopagent, "stop").then(() => renderOverview()); return; }
  const gi = e.target.closest("[data-goinbox]");
  if (gi) { switchTab("inbox"); return; }
  const ask = e.target.closest("[data-ask]");
  if (ask) { e.preventDefault(); askAbout(ask.dataset.ask); return; }
  const pj = e.target.closest("[data-proj]");
  if (pj) { e.preventDefault(); openProject(pj.dataset.proj); return; }
  const ss = e.target.closest("[data-sess]");
  if (ss) { const s = INV.sessions.concat(INV.otherSessions).find((x) => x.id === ss.dataset.sess);
    if (s && s.project) { openProject(s.project); setTimeout(() => { const el = document.getElementById("s-" + s.id); el && el.scrollIntoView({ block: "center" }); el && (el.querySelector("details") || {}).setAttribute?.("open", ""); }, 30); } return; }
  const pl = e.target.closest("[data-plan]");
  if (pl) { const [p, path] = pl.dataset.plan.split("|"); openPlan(p, path); }
});
$$("#projTable th[data-sort]").forEach((th) => th.onclick = () => {
  if (ui.projSort === th.dataset.sort) ui.projAsc = !ui.projAsc; else { ui.projSort = th.dataset.sort; ui.projAsc = th.dataset.sort === "name" || th.dataset.sort === "family"; }
  renderProjects();
});
["#projSearch", "#projFamily", "#projActivity", "#projClaude", "#projDirty"].forEach((s) => $(s).addEventListener("input", renderProjects));
["#sessSearch", "#sessProject", "#sessState", "#sessOther"].forEach((s) => $(s).addEventListener("input", renderSessions));
["#planSearch", "#planProject", "#planChecklist"].forEach((s) => $(s).addEventListener("input", renderPlans));
$("#heatMetric").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; ui.heat = b.dataset.m; $$("#heatMetric button").forEach((x) => x.classList.toggle("on", x === b)); renderHeatmap(); };
$("#refreshBtn").onclick = () => load(true);
const savedTheme = localStorage.getItem("orch-theme"); if (savedTheme) document.documentElement.dataset.theme = savedTheme;
$("#themeBtn").onclick = () => { const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark"; document.documentElement.dataset.theme = t; localStorage.setItem("orch-theme", t); };
if (location.hash) switchTab(location.hash.slice(1));
load();
setInterval(() => { if (!document.hidden && $("#drawer").hidden) load(); }, 20000);

/* ---------- pending queue (approvals + questions) and delegations ---------- */
let QUEUE = [], DELEGS = [], pendingSig = "";
const OPEN_ST = ["pending", "escalated"];
async function postJSON(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || r.statusText);
  return d;
}
function itemWhat(it) {
  if (it.type === "question") return esc(it.question || "");
  const inp = it.input || {};
  return `<b>${esc(it.tool)}</b> <code>${esc(inp.command || inp.file_path || JSON.stringify(inp))}</code>`;
}
function sessName(it) {
  const s = INV && [...(INV.sessions || []), ...(INV.otherSessions || [])].find((x) => x.cliSessionId === it.sessionId || x.id === it.sessionId);
  return s ? s.title : String(it.sessionId || "").slice(0, 8);
}
function reviewNotListed(it) { // the card lists 40; the check itself left out the rest
  const left = Object.values(it.reviewLeftOut || {}).reduce((a, b) => a + b, 0);
  return left + Math.max(0, (it.review || []).length - 40);
}

function pendingCard(it) {
  const floor = ["floor", "auto"].includes(it.category);  // only the user approves it, and only once
  const unreviewed = it.rule === "judge:unreviewed-code";  // approves code as it is now: once only
  const q = it.type === "question";
  const opts = (it.options || []).map((o) => `<button class="ghost" data-qa="answer-opt" data-id="${esc(it.id)}" data-v="${esc(o)}">${esc(o)}${o === it.recommend ? " ★" : ""}</button>`).join(" ");
  const sev = floor ? "critical" : it.status === "escalated" ? "serious" : "info";
  return `<div class="pcard" data-id="${esc(it.id)}">
    <div class="ph"><span class="sev ${sev}">${esc(it.id)}</span> <b>${esc(it.project || "—")}</b>
      <span class="tert">${esc(sessName(it))}</span>
      <span class="pill">${esc(it.rule || it.category || it.type)}</span>
      <span class="pill st-${esc(it.status)}">${esc(it.status)}</span>
      <span class="tert" title="${esc(it.createdAt)}">waiting ${ago(it.createdAt)}</span></div>
    <div class="pw">${itemWhat(it)}</div>
    ${unreviewed && it.reviewSummary ? `<div class="small">changed code: ${esc(it.reviewSummary)}</div>
      <ul class="small tert">${(it.review || []).slice(0, 40).map((r) => `<li>${esc(r.file)}${r.line ? ":" + esc(String(r.line)) : ""} — ${esc(r.why)}${r.text ? ` <code>${esc(r.text.slice(0, 160))}</code>` : ""}</li>`).join("")}</ul>
      ${reviewNotListed(it) ? `<div class="small tert">${reviewNotListed(it)} more flagged line(s) not listed</div>` : ""}` : ""}
    ${it.meanwhile ? `<div class="tert small">meanwhile: ${esc(it.meanwhile)}</div>` : ""}
    ${it.escalation ? `<div class="small">why it's yours: ${esc(it.escalation.why)}</div>` : ""}
    <div class="pa">${q ? `${opts} <button class="primary" data-qa="answer" data-id="${esc(it.id)}">Answer…</button>`
      : `<button class="primary" data-qa="once" data-id="${esc(it.id)}" data-rev="${Number(it.rev) || 0}">Approve once</button>
         ${floor || unreviewed ? "" : `<button class="ghost" data-qa="session" data-id="${esc(it.id)}" data-rev="${Number(it.rev) || 0}" title="Allow this exact call for the rest of the session">Approve for session</button>`}
         <button class="ghost danger" data-qa="deny" data-id="${esc(it.id)}">Deny…</button>`}
      <span class="small qmsg"></span></div>
  </div>`;
}
function renderPending(force = false) {
  const open = QUEUE.filter((i) => OPEN_ST.includes(i.status));
  const sig = JSON.stringify([open.map((i) => [i.id, i.status, i.rev]), DELEGS.map((d) => d.id)]);
  const b = $("#pendingBadge");
  b.hidden = !open.length; b.textContent = open.length;
  if (sig === pendingSig && !force) return;
  pendingSig = sig;
  $("#pendingList").innerHTML = open.length ? open.map(pendingCard).join("") : `<p class="muted">Nothing pending.</p>`;
  $("#delegList").innerHTML = DELEGS.length ? DELEGS.map((d) => `<div class="drow"><span class="sev info">${esc(d.id)}</span> <b>${esc(d.project)}</b>: ${esc(d.rule)}
      ${(d.allow_floor || []).length ? `<span class="pill">lifts floor: ${esc(d.allow_floor.join(", "))}</span>` : ""}
      <span class="tert">${ago(d.createdAt)}</span> <button class="ghost danger" data-revoke="${esc(d.id)}">Revoke</button></div>`).join("")
    : `<p class="muted">No delegations. Tell the master "for &lt;project&gt;, decide … yourself" to add one.</p>`;
}
async function pollPending(force = false) {
  [QUEUE, DELEGS] = await Promise.all([fetch("/api/queue").then((r) => r.json()).catch(() => []),
    fetch("/api/delegations").then((r) => r.json()).catch(() => [])]);
  renderPending(force);
}
$("#tab-pending").addEventListener("click", async (e) => {
  const rv = e.target.closest("[data-revoke]");
  if (rv) {
    if (!confirm(`Revoke delegation ${rv.dataset.revoke}?`)) return;
    try { await postJSON(`/api/delegations/${rv.dataset.revoke}/revoke`); } catch (err) { alert(err.message); }
    return pollPending(true);
  }
  const btn = e.target.closest("[data-qa]");
  if (!btn) return;
  const id = btn.dataset.id, act = btn.dataset.qa, msg = btn.closest(".pcard").querySelector(".qmsg");
  try {
    if (act === "once" || act === "session") await postJSON(`/api/queue/${id}/decide`, { behavior: "allow", scope: act, rev: Number(btn.dataset.rev) });
    else if (act === "deny") {
      const reason = prompt(`Deny ${id}: reason and an alternative for the session`);
      if (reason === null) return;
      await postJSON(`/api/queue/${id}/decide`, { behavior: "deny", scope: "once", reason });
    } else if (act === "answer-opt") await postJSON(`/api/queue/${id}/answer`, { text: btn.dataset.v });
    else if (act === "answer") {
      const text = prompt(`Answer ${id}`);
      if (!text) return;
      await postJSON(`/api/queue/${id}/answer`, { text });
    }
    msg.textContent = "sent ✓";
  } catch (err) { msg.textContent = err.message; msg.style.color = "var(--critical)"; }
  pollPending(true);
});
pollPending(true);
setInterval(() => { if (!document.hidden) pollPending(); }, 3000);
