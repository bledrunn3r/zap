"use strict";
// ZAP web UI. Calls the authenticated API of the same origin; the token is kept
// in sessionStorage (or localStorage when "remember" is checked), never in a cookie.

const KEY = "zap.token";
const POLL_MS = 15000;
const GESTURES = { click: "Clic", double_click: "Double clic", hold: "Appui long" };
const $ = (id) => document.getElementById(id);

let token = localStorage.getItem(KEY) || sessionStorage.getItem(KEY) || "";
let sources = [];
let state = { status: null, flic: null, busy: false };
let pollTimer = null;
let toastTimer = null;

// ------------------------------------------------------------------ helpers

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}

function sourceLabel(name) {
  const s = sources.find((x) => x.name === name);
  return s ? (s.label || s.name) : name;
}

function shortName(name) {
  const label = sourceLabel(name);
  return label.replace(/\s*\(.*\)\s*$/, "") || name;
}

function targetLabel(target) {
  if (!target) return "— (ignoré)";
  if (target === "pbp") return "Picture-by-Picture (bascule)";
  return shortName(target);
}

function fmtTime(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function ago(iso) {
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (!Number.isFinite(s)) return "";
  if (s < 60) return "à l'instant";
  if (s < 3600) return `il y a ${Math.round(s / 60)} min`;
  if (s < 86400) return `il y a ${Math.round(s / 3600)} h`;
  return new Date(iso).toLocaleDateString("fr-FR", { day: "numeric", month: "short" });
}

function badge(node, text, cls) {
  node.textContent = text;
  node.className = "badge" + (cls ? " " + cls : "");
}

function toast(message, cls = "") {
  const t = $("toast");
  t.textContent = message;
  t.className = "toast" + (cls ? " " + cls : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), cls === "err" ? 8000 : 4500);
}

function setConn(kind, text) {
  $("conn").dataset.state = kind;
  $("conn-text").textContent = text;
}

class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function api(method, path) {
  let res;
  try {
    res = await fetch(path, {
      method,
      headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "network", "ZAP ne répond pas (service arrêté ?)");
  }
  let body = null;
  try { body = await res.json(); } catch { /* non-JSON */ }
  if (!res.ok) {
    const err = body && body.error ? body.error : {};
    if (res.status === 401) logout("Jeton refusé.");
    throw new ApiError(res.status, err.code || "http_" + res.status, err.message || `Erreur ${res.status}`);
  }
  return body;
}

// ------------------------------------------------------------------ auth

function showLogin(message) {
  $("app").hidden = true;
  $("logout").hidden = true;
  $("refresh").hidden = true;
  $("login").hidden = false;
  const e = $("login-error");
  e.hidden = !message;
  e.textContent = message || "";
  setConn("unknown", "Non connecté");
  $("token").focus();
}

function logout(message) {
  token = "";
  localStorage.removeItem(KEY);
  sessionStorage.removeItem(KEY);
  stopPolling();
  showLogin(message);
}

async function login(event) {
  event.preventDefault();
  token = $("token").value.trim();
  try {
    await api("GET", "/api/v1/sources");
  } catch (e) {
    if (e.status !== 401) showLogin(e.message);
    return;
  }
  (($("remember").checked) ? localStorage : sessionStorage).setItem(KEY, token);
  $("token").value = "";
  await start();
}

// ------------------------------------------------------------------ render

function renderStatus() {
  const st = state.status;
  if (!st) return;
  const hw = st.hardware || {};
  const pbpOn = hw.pbp != null && hw.pbp !== 0;

  // Current input
  if (hw.verified) {
    badge($("hw-badge"), "Confirmé par l'écran", "ok");
    $("current-label").textContent = hw.current_source ? shortName(hw.current_source)
      : `Entrée inconnue`;
    $("current-detail").textContent = `entrée ${hw.current_input}` +
      (pbpOn && st.pbp ? ` · PBP avec ${shortName(st.pbp.right)}` : "") +
      ` · lu ${fmtTime(hw.read_at)}`;
  } else {
    const busy = hw.error === "busy";
    badge($("hw-badge"), busy ? "Écran occupé" : "Lecture impossible", busy ? "warn" : "err");
    const last = st.last_confirmed;
    $("current-label").textContent = last && last.source ? shortName(last.source) : "—";
    $("current-detail").textContent = last ? `dernière lecture ${ago(last.at)}` : (hw.message || "");
  }

  // Source buttons
  const box = $("sources");
  box.replaceChildren(...sources.map((s) => {
    const isCurrent = hw.verified && hw.current_source === s.name && !pbpOn;
    const label = s.label || s.name;
    const meta = (label.match(/\((.*)\)\s*$/) || [])[1] || "";
    return el("button", {
      type: "button",
      class: "source" + (isCurrent ? " current" : ""),
      "data-source": s.name,
      title: `Afficher ${label} (entrée ${s.input})`,
      disabled: state.busy,
      onclick: () => select(s.name),
    },
    el("span", { class: "name", text: shortName(s.name) }),
    el("span", { class: "meta", text: [meta, `entrée ${s.input}`].filter(Boolean).join(" · ") }));
  }));

  // PBP
  const card = $("pbp-card");
  card.hidden = !st.pbp;
  if (st.pbp) {
    $("pbp-left").textContent = shortName(st.pbp.left);
    $("pbp-right").textContent = shortName(st.pbp.right);
    $("pbp-screen").classList.toggle("on", pbpOn);
    if (hw.pbp == null) badge($("pbp-badge"), "État inconnu", "warn");
    else badge($("pbp-badge"), pbpOn ? "Activé" : "Désactivé", pbpOn ? "on" : "");
    const mode = st.pbp.mac_mode ? `Mac en ${st.pbp.mac_mode.replace("@", " à ")} Hz` : "";
    $("pbp-detail").textContent = pbpOn
      ? `${shortName(st.pbp.left)} à gauche, ${shortName(st.pbp.right)} à droite.${mode ? ` ${mode}.` : ""}`
      : `${shortName(st.pbp.left)} à gauche, ${shortName(st.pbp.right)} à droite, en 50/50. ` +
        `Le Mac passe en ${st.pbp.mac_resolution || "résolution inchangée"} pendant le PBP. ${mode ? mode + "." : ""}`;
    $("pbp-on").disabled = state.busy || pbpOn;
    $("pbp-off").disabled = state.busy || (hw.pbp === 0);
  }

  // Service
  const b = st.backend || {};
  const rows = [
    ["Backend", b.backend === "m1ddc" ? `m1ddc ${b.version || ""}`.trim() : (b.backend || "—")],
    ["Écran", b.identifier || "—"],
    ["Dernière commande", st.last_commanded
      ? `${shortName(st.last_commanded.source)} · ${ago(st.last_commanded.at)}` : "— depuis le démarrage"],
    ["Dernière erreur", st.last_error
      ? `${st.last_error.code} · ${ago(st.last_error.at)}` : "Aucune"],
  ];
  $("diag").replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })]));
}

function renderFlic() {
  const f = state.flic;
  if (!f) return;
  if (!f.paired) {
    badge($("flic-badge"), "Non appairé", "warn");
    $("flic-detail").textContent = "Lance « zap flic pair » puis maintiens le bouton 7 s.";
  } else {
    const link = f.link;
    if (!link) badge($("flic-badge"), "Appairé", "");
    else if (link.state === "connected") badge($("flic-badge"), "Connecté", "ok");
    else badge($("flic-badge"), "Déconnecté", "err");
    const btn = f.button || {};
    const parts = [btn.name && `« ${btn.name} »`, btn.firmware != null && `firmware ${btn.firmware}`,
      link && `dernier signe de vie ${ago(link.at)}`].filter(Boolean);
    $("flic-detail").textContent = parts.join(" · ");
  }
  $("flic-mapping").replaceChildren(...Object.entries(f.mapping).flatMap(([g, t]) => [
    el("dt", { text: GESTURES[g] || g }), el("dd", { text: targetLabel(t) }),
  ]));
}

function describeEvent(e) {
  const f = e.fields;
  const ms = f.duration_ms ? `${(Number(f.duration_ms) / 1000).toFixed(1)} s` : "";
  switch (e.kind) {
    case "select": {
      const ok = f.readback === "confirmed";
      return { icon: ok ? "✓" : "!", cls: ok ? "" : "warn",
        text: `${shortName(f.source)} affiché`, small: [ok ? "confirmé" : `non confirmé (${f.readback})`, ms].join(" · ") };
    }
    case "pbp": {
      const on = f.target && f.target !== "0";
      const ok = f.readback === "confirmed";
      return { icon: "◧", cls: ok ? "" : "warn", text: `PBP ${on ? "activé" : "désactivé"}`,
        small: [ok ? "confirmé" : `non confirmé (${f.readback})`, f.mac_mode && f.mac_mode !== "None" ? `Mac ${f.mac_mode}` : "", ms].filter(Boolean).join(" · ") };
    }
    case "flic":
      return { icon: "●", cls: f.verified === "True" ? "" : "warn",
        text: `Flic : ${(GESTURES[f.gesture] || f.gesture).toLowerCase()} → ${targetLabel(f.source)}`, small: "" };
    case "flic_link":
      return { icon: "ᛒ", cls: "", text: e.message.includes("disconnected") ? "Flic déconnecté" : "Flic connecté", small: "" };
    case "warning":
      return { icon: "!", cls: "warn", text: e.message.replace(/^request_id=\S+ warning: /, ""), small: "" };
    default:
      return { icon: "×", cls: "err", text: e.message, small: "" };
  }
}

function renderActivity(events) {
  const list = $("activity");
  if (!events.length) {
    list.replaceChildren(el("li", { class: "empty", text: "Aucune activité récente." }));
    return;
  }
  // A Flic gesture and the select/pbp it triggers are logged in the same second:
  // show one line, tagged with the gesture.
  const merged = [];
  for (const e of events) {
    if (e.kind === "flic") {
      const target = e.fields.source;
      const twin = events.find((o) => o.at === e.at && !o.via &&
        ((o.kind === "select" && o.fields.source === target) || (o.kind === "pbp" && target === "pbp")));
      if (twin) { twin.via = GESTURES[e.fields.gesture] || e.fields.gesture; continue; }
    }
    merged.push(e);
  }
  list.replaceChildren(...merged.slice(0, 25).map((e) => {
    const d = describeEvent(e);
    if (e.via) d.small = [d.small, `Flic (${e.via.toLowerCase()})`].filter(Boolean).join(" · ");
    return el("li", { class: d.cls },
      el("time", { datetime: e.at, text: fmtTime(e.at) }),
      el("span", { class: "icon", "aria-hidden": "true", text: d.icon }),
      el("span", { class: "what", text: d.text }, d.small ? el("small", { text: d.small }) : null));
  }));
}

// ------------------------------------------------------------------ actions

function setBusy(busy, name) {
  state.busy = busy;
  document.querySelectorAll(".source").forEach((b) => {
    b.disabled = busy;
    b.classList.toggle("loading", busy && b.dataset.source === name);
  });
  $("pbp-on").disabled = busy;
  $("pbp-off").disabled = busy;
  if (busy) setConn("busy", "Commande en cours…");
}

function warningsText(list) {
  return list && list.length ? " — " + list.join(" ; ") : "";
}

async function select(name) {
  if (state.busy) return;
  setBusy(true, name);
  try {
    const r = await api("POST", `/api/v1/sources/${encodeURIComponent(name)}/select`);
    const secs = (r.duration_ms / 1000).toFixed(1);
    if (r.verified) toast(`${shortName(name)} affiché · confirmé en ${secs} s${warningsText(r.warnings)}`);
    else toast(`Commande envoyée mais non confirmée par l'écran (${r.readback})${warningsText(r.warnings)}`, "warn");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    state.busy = false;
    await refresh();
  }
}

async function pbp(action) {
  if (state.busy) return;
  setBusy(true);
  try {
    const r = await api("POST", `/api/v1/pbp/${action}`);
    const secs = (r.duration_ms / 1000).toFixed(1);
    const what = r.requested === "on" ? "PBP activé" : "PBP désactivé";
    if (r.verified) toast(`${what} · confirmé en ${secs} s${r.mac_mode ? ` · Mac ${r.mac_mode}` : ""}${warningsText(r.warnings)}`);
    else toast(`${what} : non confirmé par l'écran (${r.readback})${warningsText(r.warnings)}`, "warn");
  } catch (e) {
    toast(e.message, "err");
  } finally {
    state.busy = false;
    await refresh();
  }
}

// ------------------------------------------------------------------ polling

let refreshing = null;

async function refresh() {
  if (refreshing) return refreshing;
  refreshing = (async () => {
    try {
      const [status, flic, activity] = await Promise.all([
        api("GET", "/api/v1/status"),
        api("GET", "/api/v1/flic").catch(() => null),
        api("GET", "/api/v1/activity").catch(() => ({ events: [] })),
      ]);
      state.status = status;
      state.flic = flic;
      renderStatus();
      renderFlic();
      renderActivity(activity.events || []);
      if (!state.busy) setConn("ok", `À jour · ${fmtTime(new Date().toISOString())}`);
    } catch (e) {
      if (e.status !== 401) setConn("err", e.message);
    } finally {
      refreshing = null;
    }
  })();
  return refreshing;
}

function startPolling() {
  stopPolling();
  pollTimer = setInterval(() => { if (!document.hidden && !state.busy) refresh(); }, POLL_MS);
}

function stopPolling() {
  clearInterval(pollTimer);
  pollTimer = null;
}

async function start() {
  $("login").hidden = true;
  $("app").hidden = false;
  $("logout").hidden = false;
  $("refresh").hidden = false;
  setConn("busy", "Connexion…");
  try {
    sources = (await api("GET", "/api/v1/sources")).sources || [];
  } catch (e) {
    if (e.status !== 401) setConn("err", e.message);
    return;
  }
  await refresh();
  startPolling();
}

// ------------------------------------------------------------------ init

document.addEventListener("DOMContentLoaded", () => {
  $("login-form").addEventListener("submit", login);
  $("logout").addEventListener("click", () => logout());
  $("refresh").addEventListener("click", () => refresh());
  $("pbp-on").addEventListener("click", () => pbp("on"));
  $("pbp-off").addEventListener("click", () => pbp("off"));
  document.addEventListener("visibilitychange", () => { if (!document.hidden && token) refresh(); });
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "r" || e.key === "R") refresh();
  });
  if (token) start(); else showLogin();
});
