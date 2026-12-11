"use strict";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const KIND = { task: "задача", brief: "подготовлено", idea: "идея", decision: "решение", discussion: "обсуждение" };
const STATUS = { idea: "идея", ready: "готово к работе", queued: "в очереди", work: "в работе", wait: "ждёт тебя",
  answered: "ты ответил, Claude дорабатывает", done: "готово", rejected: "отклонено", taken: "взята в работу", note: "" };
const INBOX = { ok: "OK", redo: "доработка", answer: "ответ", start: "взять в работу", revise: "правки", reject: "отклонено",
  question: "вопрос", note: "сообщение", message: "сообщение" };

let S = null, rev = -1, selected = null, project = localStorage.getItem("tb_project") || "";
const COL = 190;

async function api(path, body) {
  const url = path + (path.includes("?") ? "&" : "?") + "project=" + encodeURIComponent(project);
  const r = await fetch(url, body ? { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) } : {});
  const j = await r.json();
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

const needsOwner = (c) => c.status === "wait" || (c.questions.some((q) => q.answer == null) && !["done", "rejected"].includes(c.status));
const ago = (t) => new Date(t * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });

async function load(force) {
  try {
    if (!force && S) {
      const r = await api("/api/rev");
      if (r.rev === rev) return;
    }
    S = await api("/api/state");
    rev = S.rev;
    if (!project) project = S.project;
    render();
  } catch (e) { console.error(e); }
}

function render() {
  const ps = $("#project");
  ps.innerHTML = S.projects.map((p) => `<option ${p === S.project ? "selected" : ""}>${esc(p)}</option>`).join("");
  const c = S.counts;
  $("#counts").textContent = `в работе ${c.work} · очередь ${c.queued} · ждут тебя ${c.wait_owner} · готово ${c.done}`;
  document.title = (c.wait_owner ? `(${c.wait_owner}) ` : "") + "Доска · " + S.project;
  renderSide();
  renderBoard();
  if (selected) openCard(selected, true);
}

function item(card, extra = "") {
  const m = card.thread ? `<span class="m">${esc(card.thread)}</span>` : "";
  return `<div class="item ${card.status}" data-id="${card.id}"><span class="t">#${card.id} ${esc(card.title)}</span>${m}${extra}</div>`;
}
function fill(sel, cards, fn = (x) => item(x)) {
  $(sel).innerHTML = cards.length ? cards.map(fn).join("") : `<div class="empty">пусто</div>`;
}

function renderSide() {
  const cards = S.cards;
  const wait = cards.filter(needsOwner);
  const queue = cards.filter((x) => x.status === "queued");
  const work = cards.filter((x) => ["work", "answered"].includes(x.status));
  const ready = cards.filter((x) => x.status === "ready");
  $("#nWait").textContent = wait.length; $("#nQueue").textContent = queue.length; $("#nWork").textContent = work.length;
  $("#nReady").textContent = ready.length;
  fill("#listWait", wait);
  fill("#listQueue", queue, (x) => item(x, `<button data-move="top" title="наверх">⤒</button><button data-move="up" title="выше">↑</button><button data-deq title="убрать из очереди">✕</button>`));
  fill("#listWork", work);
  fill("#listReady", ready);
  const f = $("#ideaFilter").value, q = $("#ideaSearch").value.toLowerCase();
  const ideas = cards.filter((x) => x.kind === "idea")
    .filter((x) => f === "all" || (f === "open" ? x.status === "idea" : x.status === f))
    .filter((x) => !q || (x.title + " " + x.owner_words + " " + x.summary).toLowerCase().includes(q));
  $("#nIdeas").textContent = cards.filter((x) => x.kind === "idea" && x.status === "idea").length;
  fill("#listIdeas", ideas);
  const mine = S.inbox.filter((i) => i.sender === "owner").slice(0, 12);
  $("#listInbox").innerHTML = mine.length ? mine.map((i) =>
    `<div class="item" ${i.card_id ? `data-id="${i.card_id}"` : ""}><span class="t">${i.done_at ? "✓" : "…"} ${esc(INBOX[i.kind] || i.kind)}${i.card_title ? " · " + esc(i.card_title) : ""}${i.text ? ": " + esc(i.text.slice(0, 60)) : ""}</span><span class="m">${esc(i.recipient)}</span></div>`).join("")
    : `<div class="empty">пусто</div>`;
  $("#listThreads").innerHTML = S.threads.length ? S.threads.map((t) =>
    `<div class="item"><span class="t">${esc(t.name)}</span><span class="m">${ago(t.last_seen)}</span></div>`).join("") : `<div class="empty">пока никого</div>`;
}

function renderBoard() {
  const board = $("#board");
  const showHidden = $("#showHidden").checked;
  const visible = S.cards.filter((c) => c.kind !== "idea" && !["ready", "rejected"].includes(c.status));
  const lanes = S.lanes.filter((l) => showHidden || !l.hidden);
  const laneIds = new Set(lanes.map((l) => l.id));
  const rows = [...lanes, { id: null, title: "Без ветки", branch: null }];
  const byId = new Map(S.cards.map((c) => [c.id, c]));
  // column = after parent and after previous card in the same lane -> the tree flows left to right
  const col = new Map(), lastInLane = new Map();
  for (const c of [...visible].sort((a, b) => a.id - b.id)) {
    const lane = laneIds.has(c.lane_id) ? c.lane_id : (c.lane_id && !showHidden ? "hidden" : null);
    if (lane === "hidden") continue;
    let k = 0;
    if (c.parent_id && col.has(c.parent_id)) k = col.get(c.parent_id) + 1;
    if (lastInLane.has(lane)) k = Math.max(k, lastInLane.get(lane) + 1);
    col.set(c.id, k); lastInLane.set(lane, k); c._lane = lane;
  }
  let html = "";
  for (const l of rows) {
    const cs = visible.filter((c) => col.has(c.id) && c._lane === l.id);
    if (l.id === null && !cs.length) continue;
    const width = (Math.max(-1, ...cs.map((c) => col.get(c.id))) + 1) * COL + 20;
    html += `<div class="lane"><div class="label"><b>${esc(l.title)}</b>${l.branch && l.branch !== l.title ? esc(l.branch) + "<br>" : ""}${l.folder ? esc(l.folder) + "<br>" : ""}${l.merged ? "слито в main " : ""}${l.note ? esc(l.note) : ""}
      ${l.id ? `<br><button data-hide="${l.id}" data-v="${l.hidden ? 0 : 1}">${l.hidden ? "вернуть" : "скрыть"}</button>` : ""}</div>
      <div class="cells" style="min-width:${width}px">${cs.map((c) => cardHtml(c, col.get(c.id))).join("")}</div></div>`;
  }
  if (!html) html = `<p class="empty" style="padding:20px">Доска пуста. Карточки появятся, когда треды начнут работу или ты возьмёшь идею в работу.</p>`;
  board.innerHTML = `<svg id="links"></svg>` + html;
  requestAnimationFrame(() => drawLinks(visible, byId));
}

function cardHtml(c, k) {
  const ask = c.questions.some((q) => q.answer == null) ? " ask" : "";
  const sub = c.summary || (c.thread ? c.thread : STATUS[c.status]);
  return `<div class="card ${c.status}${ask}${selected === c.id ? " sel" : ""}" data-id="${c.id}" style="left:${k * COL + 10}px">
    <div class="k">${esc(KIND[c.kind] || c.kind)} #${c.id}${c.status === "wait" || ask ? " · ждёт тебя" : ""}</div>
    <div>${esc(c.title)}</div><div class="s">${esc(sub.slice(0, 70))}</div></div>`;
}

function drawLinks(visible) {
  const board = $("#board"), svg = $("#links");
  const br = board.getBoundingClientRect();
  svg.setAttribute("width", board.scrollWidth); svg.setAttribute("height", board.scrollHeight);
  let paths = "";
  for (const c of visible) {
    if (!c.parent_id) continue;
    const a = board.querySelector(`.card[data-id="${c.parent_id}"]`), b = board.querySelector(`.card[data-id="${c.id}"]`);
    if (!a || !b) continue;
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const x1 = ra.right - br.left, y1 = ra.top + ra.height / 2 - br.top, x2 = rb.left - br.left, y2 = rb.top + rb.height / 2 - br.top;
    const dash = Math.abs(y1 - y2) > 5 ? ' stroke-dasharray="4 3"' : "";
    paths += `<path d="M${x1},${y1} C${x1 + 30},${y1} ${x2 - 30},${y2} ${x2},${y2}" fill="none" stroke="#999" stroke-width="1.3"${dash}/>`;
  }
  svg.innerHTML = paths;
}

async function openCard(id, quiet) {
  selected = id;
  document.querySelectorAll(".card.sel").forEach((e) => e.classList.remove("sel"));
  document.querySelector(`.card[data-id="${id}"]`)?.classList.add("sel");
  let c;
  try { c = await api(`/api/cards/${id}`); } catch (e) { return; }
  const p = $("#panel");
  const keepText = {};
  p.querySelectorAll("textarea[id]").forEach((t) => (keepText[t.id] = t.value));
  p.hidden = false;
  const nav = [
    ...c.ancestry.slice().reverse().map((a) => `<a data-open="${a.id}">← ${esc(a.title)}</a>`),
    ...c.children.map((k) => `<a data-open="${k.id}">→ ${esc(k.title)}</a>`),
  ].join(" ");
  let need = "";
  if (c.status === "wait") {
    const all = c.checks.every((x) => x.done);
    need += `<div class="need"><h4>Что от тебя нужно: проверь</h4>
      ${c.checks.map((x, i) => `<label><input type="checkbox" data-check="${i}" ${x.done ? "checked" : ""}> <span>${esc(x.text)}</span></label>`).join("")}
      <div class="actions"><button class="primary" data-act="ok" ${all ? "" : "disabled"}>OK</button></div>
      <textarea id="redoText" rows="2" placeholder="Что доработать"></textarea>
      <div class="actions"><button class="warn" data-act="redo">Нужна доработка</button></div></div>`;
  }
  const open = c.questions.filter((q) => q.answer == null);
  if (open.length) {
    need += `<div class="need"><h4>Вопрос${open.length > 1 ? "ы" : ""}</h4>${open.map((q) => `
      <div><b>${esc(q.text)}</b>${q.why ? `<div class="meta">${esc(q.why)}</div>` : ""}
      <div class="opts">${q.options.map((o, i) => `<button data-q="${q.id}" data-a="${esc(o)}" class="${q.recommended === i ? "rec" : ""}">${esc(o)}</button>`).join("")}</div>
      <textarea id="qa${q.id}" rows="2" placeholder="Свой ответ"></textarea>
      <div class="actions"><button data-q="${q.id}" data-own="1">Ответить своим текстом</button></div></div>`).join("")}</div>`;
  }
  const answered = c.questions.filter((q) => q.answer != null);
  const acts = [];
  if (c.kind === "idea" && ["idea"].includes(c.status)) acts.push(`<button class="primary" data-act="start">Взять в работу</button>`, `<button data-act="reject">Отклонить</button>`);
  if (c.status === "ready") acts.push(`<button class="primary" data-act="start">Взять в работу</button>`, `<button data-act="revise">Отправить правки</button>`, `<button data-act="reject">Отклонить</button>`);
  if (c.status === "queued") acts.push(`<button data-act="dequeue">Убрать из очереди</button>`);
  if (c.status === "rejected") acts.push(`<button data-act="restore">Вернуть</button>`);
  const secs = c.sections.map((s, i) => `<details ${i === 0 || s.h === "Что стало" ? "open" : ""}><summary>${esc(s.h)}</summary><div class="body">${esc(s.text)}</div></details>`).join("");
  p.innerHTML = `<button class="close ghost" data-close>✕</button>
    <div class="meta">${esc(KIND[c.kind] || c.kind)} #${c.id} · ${esc(STATUS[c.status] ?? c.status)}${c.thread ? " · ведёт " + esc(c.thread) : ""}</div>
    <h2>${esc(c.title)}</h2>
    ${c.summary ? `<div>${esc(c.summary)}</div>` : ""}
    <div class="nav">${nav}</div>
    ${c.owner_words ? `<div class="said">«${esc(c.owner_words)}»</div>` : ""}
    ${c.origin ? `<div class="meta">Откуда: ${esc(c.origin)}</div>` : ""}
    ${c.reject_reason ? `<div class="meta">Отклонено: ${esc(c.reject_reason)}</div>` : ""}
    ${need}
    ${acts.length ? `<textarea id="actText" rows="2" placeholder="Комментарий (для правок и отклонения — обязательно)"></textarea><div class="actions">${acts.join("")}</div>` : ""}
    <div class="err" id="err"></div>
    ${secs}
    ${answered.length ? `<details ${c.kind === "decision" ? "open" : ""}><summary>Вопросы и ответы</summary>${answered.map((q) => `<div class="body"><b>${esc(q.text)}</b> → ${esc(q.answer)}</div>`).join("")}</details>` : ""}
    ${c.checks.length && c.status !== "wait" ? `<details><summary>Шаги проверки</summary>${c.checks.map((x) => `<div class="body">${x.done ? "☑" : "☐"} ${esc(x.text)}</div>`).join("")}</details>` : ""}
    <details><summary>Спросить Claude</summary><textarea id="askText" rows="2" placeholder="Вопрос по этой карточке"></textarea><div class="actions"><button data-act="question">Спросить</button></div></details>
    <details><summary>История</summary><div class="hist">${c.history.map((h) => `<div>${ago(h.at)} · ${esc(h.actor)} · ${esc(h.type)} ${esc(h.text)}</div>`).join("")}</div></details>`;
  for (const [k, v] of Object.entries(keepText)) { const t = p.querySelector("#" + k); if (t) t.value = v; }
  if (!quiet) p.scrollTop = 0;
}

async function act(id, action, text, answers) {
  try {
    await api(`/api/cards/${id}/action`, { action, text, answers });
    await load(true);
  } catch (e) { const er = $("#err"); if (er) er.textContent = e.message; else alertBox(e.message); }
}
function alertBox(m) { console.warn(m); }

document.addEventListener("click", async (ev) => {
  const t = ev.target;
  const card = t.closest("[data-id]");
  if (t.dataset.move) { ev.stopPropagation(); await api(`/api/cards/${card.dataset.id}/move`, { direction: t.dataset.move }); return load(true); }
  if (t.hasAttribute("data-deq")) { ev.stopPropagation(); return act(+card.dataset.id, "dequeue", ""); }
  if (t.dataset.hide) { await api(`/api/lanes/${t.dataset.hide}/hidden`, { hidden: t.dataset.v === "1" }); return load(true); }
  if (t.dataset.open) return openCard(+t.dataset.open);
  if (t.hasAttribute("data-close")) { $("#panel").hidden = true; selected = null; document.querySelectorAll(".card.sel").forEach((e) => e.classList.remove("sel")); return; }
  if (t.dataset.act) {
    const a = t.dataset.act;
    const text = a === "redo" ? $("#redoText").value : a === "question" ? $("#askText").value : ($("#actText")?.value || "");
    return act(selected, a, text);
  }
  if (t.dataset.q) {
    const ans = t.dataset.own ? $("#qa" + t.dataset.q).value.trim() : t.dataset.a;
    if (!ans) return;
    return act(selected, "answer", "", { [t.dataset.q]: ans });
  }
  if (card && !t.closest("#panel")) return openCard(+card.dataset.id);
});
document.addEventListener("change", async (ev) => {
  const t = ev.target;
  if (t.dataset.check !== undefined) {
    await api(`/api/cards/${selected}/check`, { index: +t.dataset.check, done: t.checked });
    return load(true);
  }
});
$("#noteSend").onclick = async () => {
  const text = $("#noteText").value.trim(); if (!text) return;
  await api("/api/note", { text }); $("#noteText").value = ""; load(true);
};
$("#ideaAdd").onclick = async () => {
  const text = $("#noteText").value.trim(); if (!text) return;
  const title = text.split(/[.!?\n]/)[0].split(/\s+/).slice(0, 6).join(" ");
  try { await api("/api/cards", { kind: "idea", title, text, force: true }); $("#noteText").value = ""; load(true); }
  catch (e) { console.warn(e); }
};
$("#project").onchange = (e) => { project = e.target.value; localStorage.setItem("tb_project", project); selected = null; $("#panel").hidden = true; load(true); };
$("#showHidden").onchange = () => renderBoard();
$("#ideaFilter").onchange = () => renderSide();
$("#ideaSearch").oninput = () => renderSide();
$("#helpBtn").onclick = () => ($("#help").hidden = !$("#help").hidden);
window.addEventListener("resize", () => S && renderBoard());

load(true);
setInterval(() => { if (!document.hidden) load(false); }, 3000);
