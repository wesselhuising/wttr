// The hub's read-only board. Every piece of text from the API is set with textContent.
"use strict";
const COLUMNS = [["inbox", "Inbox"], ["todo", "To do"], ["doing", "Doing"], ["done", "Done"]];
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = String(text);
  return node;
};

async function api(path) {
  const token = localStorage.getItem("wttr-token") || "";
  const resp = await fetch(path, { headers: { Authorization: "Bearer " + token } });
  if (resp.status === 401) { localStorage.removeItem("wttr-token"); show(); throw new Error("token refused"); }
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.error || resp.status);
  return data;
}

function ticketRow(t) {
  const row = el("div", "ticket");
  row.append(el("div", "title", "#" + t.id + " " + t.title));
  const who = t.agent === "working" ? "agent working" : t.agent === "queued" ? "queued" : t.agent === "waiting" ? "needs you" : "";
  row.append(el("div", "meta", [t.machine, t.project, who, t.comments ? t.comments + " comments" : ""].filter(Boolean).join(" · ")));
  row.addEventListener("click", () => openTicket(t));
  return row;
}

async function openTicket(t) {
  const box = $("detail");
  const full = await api("/tickets/" + t.id + "?machine=" + encodeURIComponent(t.machine));
  box.replaceChildren(el("h2", "", "#" + full.id + " " + full.title));
  box.append(el("div", "meta", [full.machine, full.project, full.status, full.updated_at].join(" · ")));
  if (full.body) box.append(el("pre", "", full.body));
  for (const c of full.comments || []) {
    box.append(el("div", "meta", c.created_at + "  " + c.author));
    box.append(el("pre", "", c.body));
  }
  const close = el("button", "", "close");
  close.addEventListener("click", () => { box.hidden = true; });
  box.append(close);
  box.hidden = false;
  box.scrollIntoView({ behavior: "smooth" });
}

async function load() {
  const [status, tickets, schedules] = await Promise.all([api("/status"), api("/tickets"), api("/schedules")]);
  $("status").textContent = status.machines.map((m) => m.name + " synced " + m.synced_at).join(" · ") || "no machine has synced yet";
  const cols = $("columns");
  cols.replaceChildren();
  for (const [key, label] of COLUMNS) {
    const list = tickets.filter((t) => t.status === key);
    const box = el("section", "box");
    box.append(el("h2", key === "todo" ? "on" : "", label + " " + list.length));
    (key === "done" ? list.slice(0, 15) : list).forEach((t) => box.append(ticketRow(t)));
    cols.append(box);
  }
  const sched = $("schedules");
  sched.replaceChildren();
  for (const s of schedules) {
    const row = el("div", "row");
    row.append(el("span", s.last_state === "running" ? "on" : "", s.machine + " · " + s.name));
    row.append(el("span", "dim", s.paused ? "paused" : (s.last_state || "never run") + (s.next_fire ? " · next " + s.next_fire : "")));
    sched.append(row);
  }
}

function show() {
  const has = Boolean(localStorage.getItem("wttr-token"));
  $("login").hidden = has;
  $("board").hidden = !has;
  $("forget").hidden = !has;
  if (has) load().catch((e) => { $("status").textContent = "error: " + e.message; });
}

document.addEventListener("DOMContentLoaded", () => {
  $("login").addEventListener("submit", (ev) => {
    ev.preventDefault();
    localStorage.setItem("wttr-token", $("token").value.trim());
    show();
  });
  $("forget").addEventListener("click", () => { localStorage.removeItem("wttr-token"); show(); });
  show();
  setInterval(() => { if (localStorage.getItem("wttr-token")) load().catch(() => {}); }, 15000);
});
