// SPDX-License-Identifier: AGPL-3.0-only
// The Ahoy window. It shows what /api/status says and calls a few actions; all decisions are made
// by the launcher (ahoy_launcher.control). Every element is built with createElement/textContent:
// folder names, log lines and everything in a session (what the agent wrote, commands, file names,
// what was said to the phone) are data, never markup. Nothing here is a link and nothing is loaded.
(() => {
  "use strict";
  const boot = JSON.parse(document.getElementById("boot").textContent);
  const KEY = boot.key;
  const T = boot.strings;
  const preview = boot.preview || null;
  const root = document.documentElement;
  const app = document.getElementById("app");

  // ── theme: follows the system ──────────────────────
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  const applyTheme = () => { root.dataset.theme = (preview && preview.theme) || (dark.matches ? "dark" : "light"); };
  applyTheme();
  dark.addEventListener("change", applyTheme);

  // ── helpers ────────────────────────────────────────
  const t = (key, values) => {
    let text = T[key] || key;
    for (const name in values || {}) text = text.split("{" + name + "}").join(String(values[name]));
    return text;
  };
  const h = (tag, props, ...children) => {
    const node = document.createElement(tag);
    for (const name in props || {}) {
      const value = props[name];
      if (value === false || value === null || value === undefined) continue;
      if (name === "class") node.className = value;
      else if (name === "onclick") node.addEventListener("click", value);
      else if (name === "id") node.dataset.id = value;
      else if (value === true) node.setAttribute(name, "");
      else node.setAttribute(name, value);
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  };
  const button = (id, label, onclick, props) => h("button", Object.assign({ id, type: "button", onclick }, props), label);

  async function api(path, body) {
    const options = { method: body === undefined ? "GET" : "POST", headers: { "X-Ahoy-Key": KEY }, cache: "no-store" };
    // The launcher shows no tray notice for what can be seen here: say when this window is in front.
    if (path === "/api/status" && document.visibilityState === "visible" && document.hasFocus()) options.headers["X-Ahoy-Front"] = "1";
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    if (!response.ok) throw new Error("HTTP " + response.status);
    return response.json();
  }

  // ── state ──────────────────────────────────────────
  let state = null;        // the last /api/status
  let failures = 0;        // polls that failed in a row
  let lastDrawn = "";
  let sessions = null;     // the last /api/sessions
  let detail = null;       // the open session: { id, session, lines, next, requests, earlier, error }
  let toBottom = false;    // show the end of the conversation at the next drawing
  const ui = {
    menu: false, about: false, removing: null, checklist: false, pairing: null, pairingBase: 0,
    trouble: false, copied: null, lost: false, busy: {},
    tab: null, open: null, expanded: {}, armed: {}, deciding: null, answer: null,
    stopping: false, stopBusy: false, stopped: null,   // Stop: confirm shown, request on its way, how it ended
    focusSeq: null,                                    // the last clicked notice this page acted on
  };

  async function refresh() {
    try {
      state = await api("/api/status");
      failures = 0;
      ui.lost = false;
      if (ui.pairing && ui.pairing.ok && state.phone.connected > ui.pairingBase) closePairing();
      if (ui.tab === null) {
        // Getting started first; once it is done the window opens on the sessions.
        const list = state.checklist;
        ui.tab = list.folder && list.agent && list.paired ? "sessions" : "settings";
      }
      await refreshSessions();
      // A notice at the tray icon was clicked: open the session it was about, once.
      if (state.focus && state.focus.seq !== ui.focusSeq) {
        ui.focusSeq = state.focus.seq;
        ui.tab = "sessions";
        ui.menu = false; ui.about = false; ui.pairing = null;
        if (state.phase === "running" && ui.open !== state.focus.session) await openSession(state.focus.session);
      }
    } catch (error) {
      failures += 1;
      if (failures >= 3) ui.lost = true;
    }
    render();
  }

  // ── sessions ───────────────────────────────────────
  async function refreshSessions() {
    if (state.phase !== "running") {
      sessions = { ok: false, reason: "stopped" };
      if (detail) detail.error = "stopped";
      return;
    }
    try {
      sessions = await api("/api/sessions");
    } catch (error) {
      sessions = { ok: false, reason: "unreachable" };
    }
    if (ui.open) await refreshDetail();
  }

  async function refreshDetail() {
    const id = ui.open;
    if (!detail || detail.id !== id) detail = { id, session: null, lines: [], next: 0, requests: [], earlier: false, error: null };
    let found;
    try {
      found = await api("/api/session?id=" + encodeURIComponent(id) + "&after=" + detail.next);
    } catch (error) {
      found = { ok: false, reason: "unreachable" };
    }
    if (ui.open !== id || !detail || detail.id !== id) return;   // the user went back meanwhile
    if (!found.ok) {
      detail.error = found.reason;
      return;
    }
    const atEnd = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 60;
    const last = detail.lines.length ? detail.lines[detail.lines.length - 1].seq : 0;
    const fresh = found.lines.filter((line) => line.seq > last);
    const before = detail.requests.map((request) => request.id).join(" ");
    detail.error = null;
    detail.session = found.session;
    detail.lines = detail.lines.concat(fresh);
    detail.next = found.next;
    detail.earlier = detail.earlier || found.earlier;
    detail.requests = found.requests;
    for (const request of found.requests) arm(request.id);
    const changed = fresh.length > 0 || before !== found.requests.map((request) => request.id).join(" ");
    if (changed && atEnd) toBottom = true;
  }

  // Allow / Deny can be pressed a moment after a request appears, not at once: a request that
  // arrives just as the user clicks must not get the click that was meant for something else.
  function arm(id) {
    if (id in ui.armed) return;
    ui.armed[id] = !!preview;
    if (!preview) setTimeout(() => { if (id in ui.armed) { ui.armed[id] = true; render(); } }, 900);
  }

  async function openSession(id) {
    ui.open = id;
    ui.expanded = {};
    ui.armed = {};
    ui.answer = null;
    ui.stopping = false;
    ui.stopped = null;
    detail = null;
    toBottom = true;
    await refreshDetail();
    toBottom = true;
    render();
  }

  function closeSession() {
    ui.open = null;
    ui.answer = null;
    ui.deciding = null;
    ui.stopping = false;
    ui.stopped = null;
    detail = null;
    render();
    window.scrollTo(0, 0);
  }

  // Stop is for the session on screen. The launcher passes it on only for a session it listed, and
  // says "stale" when there was nothing left to stop (finished, or stopped on the phone).
  async function stopSession() {
    if (ui.stopBusy || !detail) return;
    const session = detail.id;
    ui.stopBusy = true;
    render();
    let result;
    try {
      result = (await api("/api/sessions/stop", { session })).result;
    } catch (error) {
      result = "failed";
    }
    ui.stopBusy = false;
    ui.stopping = false;
    if (ui.open === session) ui.stopped = result === "stopped" ? "done" : result === "stale" || result === "refused" ? "stale" : "failed";
    await refresh();
  }

  // The answer is for one request: the one this button was drawn for. The launcher checks that
  // it is still the one waiting and answers "stale" otherwise.
  async function decide(request, decision) {
    if (ui.deciding || !ui.armed[request.id] || !detail) return;
    const session = detail.id;
    ui.deciding = request.id;
    ui.answer = null;
    render();
    let result;
    try {
      result = (await api("/api/sessions/decide", { session, request: request.id, decision })).result;
    } catch (error) {
      result = "failed";
    }
    ui.deciding = null;
    if (result === "allowed" || result === "denied") ui.answer = null;
    else ui.answer = result === "stale" || result === "refused" ? "stale" : "failed";
    if (ui.answer && detail) detail.requests = detail.requests.filter((item) => item.id !== request.id || ui.answer === "failed");
    await refresh();
  }

  async function act(name, path, body) {
    if (ui.busy[name]) return null;
    ui.busy[name] = true;
    render();
    try {
      return await api(path, body === undefined ? {} : body);
    } catch (error) {
      return null;
    } finally {
      delete ui.busy[name];
      await refresh();
    }
  }

  // ── actions ────────────────────────────────────────
  const start = () => act("power", "/api/start");
  const stop = () => act("power", "/api/stop");
  const pickFolder = () => { ui.removing = null; return act("pick", "/api/folders/pick"); };
  const recheck = () => act("agents", "/api/agents/recheck");
  const openLogs = () => { ui.menu = false; return act("logs", "/api/logs/open"); };

  async function showPairing() {
    ui.menu = false;
    ui.trouble = false;
    ui.pairing = { loading: true };
    ui.pairingBase = state ? state.phone.connected : 0;
    render();
    try {
      ui.pairing = await api("/api/pairing", {});
    } catch (error) {
      ui.pairing = { ok: false, error: "settings" };
    }
    render();
  }
  function closePairing() { ui.pairing = null; render(); }   // the code is dropped, not kept around

  async function copy(id, text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch (error) {
      return;
    }
    ui.copied = id;
    render();
    setTimeout(() => { if (ui.copied === id) { ui.copied = null; render(); } }, 1600);
  }

  // ── pieces of the page ─────────────────────────────
  const service = (name) => t("service_" + name);

  function statusRow() {
    const phase = state.phase;
    const dot = phase === "running" ? "running" : phase === "failed" ? "failed" : phase === "stopped" ? "" : "busy";
    let sub = t("sub_" + phase);
    if (phase === "restarting" && state.reason === "folders") sub = t("sub_restarting_folders");
    let power;
    if (phase === "stopped") power = button("power", t("btn_start"), start, { class: "primary", disabled: !!ui.busy.power });
    else if (phase === "failed") power = null;   // Retry is in the card that says what went wrong
    else power = button("power", t("btn_stop"), stop, { disabled: phase === "stopping" || !!ui.busy.power });
    return h("header", { class: "status" },
      h("span", { class: "dot " + dot }),
      h("div", { class: "status-text" },
        h("div", { class: "status-title", role: "status" }, t("status_" + phase)),
        h("div", { class: "status-sub" }, sub)),
      h("div", { class: "status-actions" },
        power,
        button("more", "⋯", (event) => { event.stopPropagation(); ui.menu = !ui.menu; render(); },
          { class: "icon", "aria-label": t("btn_more"), "aria-haspopup": "menu", "aria-expanded": String(ui.menu) })),
      ui.menu ? menu() : null);
  }

  function menu() {
    const auto = state.autostart;
    const item = (id, label, onclick, check) => h("button", { id, type: "button", role: "menuitem", onclick },
      h("span", { class: "check" }, check ? "✓" : ""), label);
    return h("div", { class: "menu", role: "menu", onclick: (event) => event.stopPropagation() },
      auto.supported ? item("m-auto", t("menu_autostart"),
        () => act("auto", "/api/autostart", { enabled: !auto.enabled }), auto.enabled) : null,
      state.notify && state.notify.supported ? item("m-notify", t("menu_notify"),
        () => act("notify", "/api/notify", { enabled: !state.notify.enabled }), state.notify.enabled) : null,
      item("m-logs", t("menu_logs"), openLogs),
      item("m-gs", t("menu_getting_started"), () => { ui.menu = false; ui.checklist = true; ui.tab = "settings"; ui.open = null; detail = null; render(); window.scrollTo(0, 0); }),
      item("m-about", t("menu_about"), () => { ui.menu = false; ui.about = true; render(); }),
      h("hr"),
      item("m-quit", t("menu_quit"), () => { ui.menu = false; act("quit", "/api/quit"); }));
  }

  function command(id, text) {
    return h("div", { class: "command" },
      h("code", { class: "selectable" }, text),
      button("copy-" + id, ui.copied === id ? t("copied") : t("btn_copy"), () => copy(id, text)));
  }

  function failureCards() {
    return state.failures.map((item, index) => {
      const name = item.service ? service(item.service) : "";
      let what;
      if (item.kind === "port") what = t("fail_port", { port: item.port, service: name });
      else if (item.kind === "exited") what = t("fail_exited", { service: name, code: item.code });
      else if (item.kind === "died") what = t("fail_died", { service: name, code: item.code });
      else if (item.kind === "timeout") what = t("fail_timeout", { service: name, seconds: item.seconds });
      else what = t("fail_error");
      const busy = item.kind === "port" || item.port_hint;
      return h("section", { class: "card failure" },
        h("p", { class: "what" }, what),
        item.kind !== "port" && item.port_hint ? h("p", {}, t("fail_port_hint", { port: item.port })) : null,
        busy && item.port ? [h("p", { class: "command-hint" }, t("fail_port_find")),
          command("find-" + index, "netstat -ano | findstr :" + item.port)] : null,
        (item.logs || []).map((log) => [
          h("p", { class: "log-title" }, t("fail_log", { file: log.file })),
          h("pre", { class: "log selectable", tabindex: "0" }, log.lines.join("\n"))]),
        index === state.failures.length - 1 ? h("div", { class: "row-actions" },
          button("retry", t("btn_retry"), start, { class: "primary", disabled: !!ui.busy.power }),
          button("logs", t("btn_open_logs"), openLogs)) : null);
    });
  }

  function checklist() {
    const list = state.checklist;
    const allDone = list.folder && list.agent && list.paired;
    if (allDone && !ui.checklist) return null;
    const step = (done, label, action) => h("li", { class: done ? "done" : "" },
      h("span", { class: "mark", "aria-hidden": "true" }, done ? "✓" : ""),
      h("span", { class: "label" }, label),
      done ? null : action);
    const agentLabel = list.agent
      ? (list.agent_signed_in ? t("gs_agent_done", { agent: list.agent_title }) : list.agent_title + " · " + t("agent_installed"))
      : t("gs_agent");
    return h("section", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, t("gs_title")),
        allDone ? button("gs-hide", t("gs_hide"), () => { ui.checklist = false; render(); }, { class: "quiet" }) : null),
      h("ul", { class: "steps" },
        step(list.folder, t("gs_folder"),
          button("gs-folder", t("gs_folder_btn"), pickFolder, { disabled: state.picking || !!ui.busy.pick })),
        step(list.agent, agentLabel,
          button("gs-agent", t("gs_agent_btn"), () => {
            const target = document.getElementById("agents");
            if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
          })),
        step(list.paired, list.paired ? t("gs_pair_done") : t("gs_pair"),
          button("gs-pair", t("gs_pair_btn"), showPairing))),
      allDone ? h("p", { class: "hint" }, t("gs_done")) : null);
  }

  function notice() {
    const note = state.notice;
    if (state.picking) return h("div", { class: "bar", role: "status" }, t("folders_picking"));
    if (!note) return null;
    const path = note.path ? h("div", { class: "path selectable" }, note.path) : null;
    const dismiss = button("n-ok", t("btn_ok"), () => act("notice", "/api/notice/dismiss"));
    if (note.kind === "broad") {
      return h("div", { class: "bar warn", role: "alert" },
        h("div", { class: "bar-title" }, t("wide_title")), path, h("p", {}, t("wide_body")),
        h("div", { class: "row-actions" },
          button("n-wide", t("wide_confirm"), () => act("notice", "/api/folders/confirm")),
          button("n-cancel", t("wide_cancel"), () => act("notice", "/api/folders/cancel"), { class: "primary" })));
    }
    if (note.kind === "refused") {
      return h("div", { class: "bar bad", role: "alert" },
        h("div", { class: "bar-title" }, t("refused_title")), path,
        h("p", {}, T["reason_" + note.code] || t("reason_unknown")),
        h("div", { class: "row-actions" }, dismiss));
    }
    const words = { exists: "notice_exists", expired: "notice_expired", no_dialog: "notice_no_dialog" }[note.kind];
    if (!words) return null;
    return h("div", { class: "bar", role: "status" }, h("p", {}, t(words)), path, h("div", { class: "row-actions" }, dismiss));
  }

  function folders() {
    const rows = state.folders.map((folder, index) => {
      const removing = ui.removing === folder.path;
      return h("div", { class: "item" },
        h("div", { class: "item-row" },
          h("span", { class: "path selectable" }, folder.path),
          removing ? null : button("rm-" + index, t("btn_remove"), () => { ui.removing = folder.path; render(); })),
        folder.ok ? null : h("div", { class: "problem" }, t("folder_problem") + " " + (T["reason_" + folder.code] || t("reason_unknown"))),
        removing ? h("div", { class: "confirm" },
          h("p", {}, t("remove_confirm")),
          h("div", { class: "row-actions" },
            button("rm-yes", t("btn_remove"), () => { ui.removing = null; act("remove", "/api/folders/remove", { path: folder.path }); }),
            button("rm-no", t("btn_cancel"), () => { ui.removing = null; render(); }, { class: "primary" }))) : null);
    });
    return h("section", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, t("folders_title")),
        button("add", t("btn_add"), pickFolder, { disabled: state.picking || !!ui.busy.pick })),
      h("p", { class: "hint" }, t("folders_hint")),
      notice(),
      rows.length ? h("div", { class: "list" }, rows) : h("div", { class: "empty" }, t("folders_empty")));
  }

  function agents() {
    const checking = state.agents_checking;
    const rows = (state.agents || []).map((agent) => {
      let words = "agent_unknown", tone = "", hint = null, text = "";
      if (agent.state === "connected") { words = "agent_connected"; tone = "ok"; }
      else if (agent.state === "logged_out") { words = "agent_logged_out"; tone = "bad"; hint = "agent_login"; text = agent.login; }
      else if (agent.state === "missing") { words = "agent_missing"; hint = "agent_install"; text = agent.install; }
      else if (agent.installed) { words = "agent_installed"; hint = "agent_login_maybe"; text = agent.login; }
      return h("div", { class: "agent" },
        h("div", { class: "agent-row" },
          h("span", { class: "agent-name" }, agent.title),
          h("span", { class: "agent-state " + tone }, (tone === "ok" ? "✓ " : "") + t(words))),
        agent.bad_path ? h("p", { class: "command-hint" }, t("agent_bad_path", { key: agent.key })) : null,
        agent.unusable ? h("p", { class: "command-hint" }, t("agent_unusable", { path: agent.unusable })) : null,
        agent.outdated
          ? [h("p", { class: "command-hint" }, t("agent_outdated", { title: agent.title, model: agent.outdated.model, needs: agent.outdated.needs })),
             command(agent.name + "-outdated", agent.outdated.update)] : null,
        agent.unusable && agent.install
          ? [h("p", { class: "command-hint" }, t("agent_update")), command(agent.name + "-update", agent.install)] : null,
        // The commands are shown while no agent is ready; once one is, the other is just a line.
        hint && text && !state.checklist.agent && !(agent.unusable && agent.state === "missing") ? [h("p", { class: "command-hint" }, t(hint)), command(agent.name, text)] : null);
    });
    const none = !checking && state.agents && !state.checklist.agent;
    return h("section", { class: "card", "data-anchor": "agents" },
      h("div", { class: "card-head" }, h("h2", {}, t("agents_title")),
        button("recheck", checking ? t("agent_checking") : t("btn_recheck"), recheck, { disabled: checking || !!ui.busy.agents })),
      rows.length ? rows : h("p", { class: "muted" }, t("agent_checking")),
      none ? h("div", { class: "bar warn" }, t("agents_none")) : null);
  }

  function phone() {
    const info = state.phone;
    let words, hint = null;
    if (state.phase === "stopped" || state.phase === "failed") words = "phone_stopped";
    else if (info.connected > 0) words = "phone_connected";
    else if (info.paired) { words = "phone_idle"; hint = "phone_idle_hint"; }
    else words = "phone_never";
    return h("section", { class: "card phone" },
      h("div", { class: "phone-text" },
        h("div", {}, h("span", { class: "phone-label" }, t("phone_label") + (boot.lang === "zh" ? "" : " ")), t(words)),
        hint ? h("div", { class: "muted small" }, t(hint)) : null),
      button("pair", t("gs_pair_btn"), showPairing, { class: "quiet" }));
  }

  // Can the iPhone get here from another network? Only shown while Ahoy runs.
  function remote() {
    if (state.phase !== "running") return null;
    let words, hint;
    if (state.remote === "online") { words = "remote_online"; hint = "remote_online_hint"; }
    else if (state.remote === "starting") { words = "remote_starting"; hint = "remote_starting_hint"; }
    else { words = "remote_off"; hint = "remote_off_hint"; }
    return h("section", { class: "card phone" },
      h("div", { class: "phone-text" },
        h("div", {}, h("span", { class: "phone-label" }, t("remote_label") + (boot.lang === "zh" ? "" : " ")), t(words)),
        h("div", { class: "muted small" }, t(hint))));
  }

  // ── tabs, the session list, one session ────────────
  function tabs() {
    const waiting = sessions && sessions.ok ? sessions.waiting : 0;
    const tab = (name) => h("button", {
      id: "tab-" + name, type: "button", role: "tab", "aria-selected": String(ui.tab === name),
      class: ui.tab === name ? "tab on" : "tab",
      onclick: () => { ui.tab = name; render(); window.scrollTo(0, 0); },
    }, t("tab_" + name),
      name === "sessions" && ui.tab !== "sessions" && waiting > 0
        ? h("span", { class: "badge", role: "status", "aria-label": t("tab_badge", { count: waiting }) }, String(waiting)) : null);
    return h("nav", { class: "tabs", role: "tablist" }, tab("sessions"), tab("settings"));
  }

  function ago(age) {
    if (age === null || age === undefined) return "";
    if (age < 60) return t("time_now");
    if (age < 3600) return t("time_min", { n: Math.floor(age / 60) });
    if (age < 86400) return t("time_hour", { n: Math.floor(age / 3600) });
    if (age < 172800) return t("time_yesterday");
    return t("time_days", { n: Math.floor(age / 86400) });
  }

  function sessionList() {
    const note = (words) => h("section", { class: "card" }, h("p", { class: "muted" }, t(words)));
    if (state.phase === "stopped" || state.phase === "failed" || state.phase === "stopping") return note("sessions_stopped");
    if (state.phase !== "running") return note("sessions_starting");
    if (!sessions) return note("sessions_loading");
    if (!sessions.ok) return note(sessions.reason === "stopped" ? "sessions_starting" : "sessions_unreachable");
    if (!sessions.sessions.length) return note("sessions_empty");
    return h("section", { class: "card sessions" }, sessions.sessions.map((row) => h("button", {
      id: "s-" + row.id, type: "button", class: "session", onclick: () => openSession(row.id),
    },
      h("span", { class: "sdot " + row.state, "aria-hidden": "true" }),
      h("span", { class: "session-main" },
        h("span", { class: "session-top" },
          h("span", { class: "session-title" }, row.title || t("session_untitled")),
          h("span", { class: "state " + row.state }, t("state_" + row.state))),
        h("span", { class: "session-sub" },
          h("span", { class: "session-folder path" }, row.folder),
          h("span", { class: "session-time" }, ago(row.age))),
        row.agent ? h("span", { class: "session-agent" }, row.agent) : null))));
  }

  function line(item) {
    const text = (value) => h("div", { class: "text selectable" }, value);
    if (item.kind === "user") {
      return h("div", { class: "line user" }, h("div", { class: "who" }, t("line_you")), text(item.text),
        item.images ? h("div", { class: "aside" }, t("line_images_user", { n: item.images })) : null);
    }
    if (item.kind === "agent") return h("div", { class: "line says" }, text(item.text));
    if (item.kind === "tool") {
      return h("div", { class: "line tool selectable" },
        h("span", { class: "tool-name" }, "· " + (item.image_tool ? t("line_image_tool") : item.name)), " ", item.text);
    }
    if (item.kind === "result") {
      const open = !!ui.expanded[item.seq];
      return h("div", { class: "line result" + (item.error ? " bad" : "") },
        h("div", { class: "result-row" },
          h("span", { class: "result-text selectable" }, "→ " + item.text),
          item.detail ? button("x-" + item.seq, t(open ? "line_less" : "line_more"),
            () => { if (open) delete ui.expanded[item.seq]; else ui.expanded[item.seq] = true; render(); }, { class: "quiet small" }) : null),
        open ? h("pre", { class: "log selectable", tabindex: "0" }, item.detail) : null);
    }
    if (item.kind === "decision") {
      return h("div", { class: "line aside " + (item.allow ? "ok" : "bad") }, (item.allow ? "✓ " : "✕ ") + t(item.allow ? "line_allowed" : "line_denied"));
    }
    if (item.kind === "turn") {
      return h("div", { class: "line turn" }, t("line_turn", { seconds: item.seconds }) + (item.cost ? " · $" + item.cost : ""));
    }
    if (item.kind === "error") return h("div", { class: "bar bad selectable" }, item.text);
    if (item.kind === "diff") {
      return h("div", { class: "line tool selectable" }, h("span", { class: "tool-name" }, "✎"), " ", item.text,
        " ", h("span", { class: "plus" }, "+" + item.added), " ", h("span", { class: "minus" }, "−" + item.removed));
    }
    if (item.kind === "changes") {
      return h("div", { class: "line aside" }, t("line_changes", { files: item.files, added: item.added, removed: item.removed }));
    }
    if (item.kind === "images") {
      return h("div", { class: "line aside" }, t("line_images_agent", { n: item.images }), item.text ? h("div", { class: "selectable" }, item.text) : null);
    }
    return null;
  }

  function requestCard(request) {
    const armed = !!ui.armed[request.id];
    const busy = ui.deciding === request.id;
    const block = (name, value) => {
      const count = value.split("\n").length;
      return h("div", { class: "field" },
        name ? h("div", { class: "field-name" }, name) : null,
        h("pre", { class: "reqtext selectable", tabindex: "0" }, value),
        h("p", { class: "scroll-hint", hidden: true }, t("req_lines", { n: count })));
    };
    const title = request.kind === "plan" ? t("req_title_plan")
      : request.kind === "choice" ? t("req_title_choice") : t("req_title", { tool: request.tool || "?" });
    return h("section", { class: "card request", role: "group", "aria-label": title },
      h("div", { class: "bar-title" }, title),
      request.description ? h("p", { class: "selectable req-words" }, request.description) : null,
      request.question ? h("p", { class: "selectable req-words" }, request.question) : null,
      detail.session ? h("p", { class: "req-folder" }, t("req_folder") + (boot.lang === "zh" ? "：" : ": "),
        h("span", { class: "path selectable" }, detail.session.folder)) : null,
      request.fields.map((field) => block(field.name, field.value)),
      request.plan ? block("", request.plan) : null,
      request.options.length ? h("ol", { class: "options selectable" }, request.options.map((option) => h("li", {}, option))) : null,
      !request.complete ? h("div", { class: "bar bad" }, t("req_too_long")) : null,
      !request.answerable ? h("p", { class: "hint" }, t("req_choice_note")) : [
        h("p", { class: "hint" }, t(request.kind === "plan" ? "req_plan_note" : "req_deny_note")),
        h("div", { class: "row-actions" },
          button("deny-" + request.id, busy ? t("req_sending") : t("req_deny"), () => decide(request, "deny"),
            { disabled: !armed || !!ui.deciding }),
          request.complete ? button("allow-" + request.id, t("req_allow"), () => decide(request, "allow"),
            { class: "primary", disabled: !armed || !!ui.deciding }) : null)]);
  }

  function answerNotice() {
    if (!ui.answer) return null;
    return h("div", { class: "bar " + (ui.answer === "stale" ? "warn" : "bad"), role: "alert" },
      h("div", { class: "bar-title" }, t("req_" + ui.answer + "_title")),
      h("p", {}, t("req_" + ui.answer + "_body")),
      h("div", { class: "row-actions" }, button("answer-ok", t("btn_ok"), () => { ui.answer = null; render(); })));
  }

  function stopNotice(active) {
    if (ui.stopping) {
      return h("div", { class: "bar warn", role: "alertdialog", "aria-label": t("btn_stop_session") },
        h("p", {}, t("stop_confirm")),
        h("div", { class: "row-actions" },
          button("stop-yes", ui.stopBusy ? t("stop_sending") : t("stop_yes"), stopSession, { disabled: ui.stopBusy }),
          button("stop-no", t("stop_no"), () => { ui.stopping = false; render(); }, { class: "primary", disabled: ui.stopBusy })));
    }
    // "Stopping" stays until the session is seen to have stopped; the other two until OK.
    if (ui.stopped === "done" && !active) return null;
    if (!ui.stopped) return null;
    const tone = ui.stopped === "done" ? "" : ui.stopped === "stale" ? " warn" : " bad";
    return h("div", { class: "bar" + tone, role: ui.stopped === "done" ? "status" : "alert" },
      h("div", { class: "bar-title" }, t("stop_" + ui.stopped + "_title")),
      h("p", {}, t("stop_" + ui.stopped + "_body")),
      ui.stopped === "done" ? null
        : h("div", { class: "row-actions" }, button("stop-ok", t("btn_ok"), () => { ui.stopped = null; render(); })));
  }

  function sessionDetail() {
    const row = detail && detail.session;
    // A session that runs or waits can be stopped from here; the question is asked in the page.
    const active = !!row && !detail.error && (row.state === "running" || row.state === "waiting");
    const gone = detail && (detail.error === "unknown" || detail.error === "stopped" || detail.error);
    // The question and its outcome sit in the head, which stays in view however far the conversation is scrolled.
    const head = h("div", { class: "detail-head" },
      h("div", { class: "detail-row" },
        button("back", "‹ " + t("btn_back"), closeSession),
        h("div", { class: "detail-title" },
          h("div", { class: "detail-name" }, row ? (row.title || t("session_untitled")) : ""),
          row ? h("div", { class: "detail-sub" },
            h("span", { class: "state " + row.state }, t("state_" + row.state)),
            h("span", { class: "path" }, row.folder), row.agent ? h("span", {}, row.agent) : null) : null),
        active && !ui.stopping && ui.stopped !== "done"
          ? button("stop-session", t("btn_stop_session"), () => { ui.stopping = true; ui.stopped = null; render(); }) : null),
      gone ? null : stopNotice(active));
    if (!detail || (!row && !detail.error)) return [head, h("p", { class: "muted pad" }, t("sessions_loading"))];
    const problem = detail.error === "unknown" ? "detail_gone" : detail.error === "stopped" ? "detail_stopped"
      : detail.error ? "sessions_unreachable" : null;
    // A file change replaces the two lines of the tool call that made it (as on the phone).
    const diffed = new Set(detail.lines.filter((item) => item.kind === "diff" && item.use).map((item) => item.use));
    const shown = detail.lines.filter((item) => !(item.use && diffed.has(item.use)
      && (item.kind === "tool" || (item.kind === "result" && !item.error))));
    return [head,
      problem ? h("div", { class: "bar", role: "status" }, t(problem)) : null,
      h("div", { class: "transcript" },
        detail.earlier ? h("div", { class: "line turn" }, t("detail_earlier")) : null,
        shown.length || detail.requests.length || problem ? shown.map(line) : h("p", { class: "muted pad" }, t("detail_empty"))),
      answerNotice(),
      problem ? null : detail.requests.map(requestCard),
      h("p", { class: "hint foot" }, t("detail_readonly"))];
  }

  function qr(code) {
    const quiet = 4, span = code.size + quiet * 2;
    let d = "";
    code.rows.forEach((row, y) => {
      for (let x = 0; x < row.length; x += 1) {
        if (row[x] !== "1") continue;
        let end = x;
        while (end < row.length && row[end] === "1") end += 1;
        d += "M" + (x + quiet) + " " + (y + quiet) + "h" + (end - x) + "v1h-" + (end - x) + "z";
        x = end;
      }
    });
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 " + span + " " + span);
    svg.setAttribute("shape-rendering", "crispEdges");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", t("pair_title"));
    const back = document.createElementNS(ns, "rect");
    back.setAttribute("width", span); back.setAttribute("height", span); back.setAttribute("fill", "#ffffff");
    const path = document.createElementNS(ns, "path");
    path.setAttribute("fill", "#000000"); path.setAttribute("d", d);
    svg.append(back, path);
    return h("div", { class: "qr" }, svg);
  }

  function pairingSheet() {
    const code = ui.pairing;
    const done = h("div", { class: "row-actions" }, button("pair-done", t("btn_done"), closePairing, { class: "primary" }));
    if (code.loading) return h("div", { class: "sheet" }, h("div", { class: "sheet-inner" }, h("h1", {}, t("pair_title"))));
    if (!code.ok) {
      return h("div", { class: "sheet", role: "dialog", "aria-modal": "true" }, h("div", { class: "sheet-inner" },
        h("h1", {}, t("pair_title")), h("div", { class: "bar bad" }, t("pair_error_" + code.error)), done));
    }
    const firewall = 'New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP -LocalPort '
      + code.port + " -Action Allow -Profile Private";
    const trouble = h("details", ui.trouble ? { open: true } : {},
      h("summary", { id: "trouble" }, t("pair_trouble")),
      h("ul", {},
        h("li", {}, t("pair_trouble_wifi")),
        h("li", {}, t("pair_trouble_firewall"), command("firewall", firewall))));
    trouble.addEventListener("toggle", () => { ui.trouble = trouble.open; });
    return h("div", { class: "sheet", role: "dialog", "aria-modal": "true" }, h("div", { class: "sheet-inner" },
      h("h1", {}, t("pair_title")),
      h("p", { class: "center" }, t("pair_steps")),
      qr(code),
      h("p", { class: "center muted small" }, t("pair_address", { address: code.host + ":" + code.port })),
      h("div", { class: "bar warn small" }, t("pair_secret")),
      code.network_public ? h("div", { class: "bar bad small" }, t("pair_trouble_public")) : null,
      trouble, done));
  }

  function aboutSheet() {
    const build = state.build;
    const dev = !build.build || build.build === "dev";
    return h("div", { class: "sheet about", role: "dialog", "aria-modal": "true" }, h("div", { class: "sheet-inner" },
      boot.icon ? h("img", { src: boot.icon, alt: "" }) : null,
      h("h1", {}, "Ahoy"),
      h("p", { class: "center muted" }, t("about_tagline")),
      h("dl", { class: "selectable" },
        h("dt", {}, t("about_version")), h("dd", {}, build.version),
        h("dt", {}, t("about_build")), h("dd", {}, dev ? t("about_dev") : build.build),
        dev || !build.commit ? null : [h("dt", {}, t("about_commit")), h("dd", {}, build.commit)]),
      h("p", { class: "center muted small" }, t("about_license")),
      h("div", { class: "row-actions" }, button("about-close", t("btn_close"), () => { ui.about = false; render(); }, { class: "primary" }))));
  }

  function lostSheet() {
    return h("div", { class: "sheet", role: "alertdialog" }, h("div", { class: "sheet-inner" },
      h("h1", {}, t("lost_title")), h("p", { class: "center" }, t("lost_body"))));
  }

  // ── drawing ────────────────────────────────────────
  function render() {
    if (!state && !ui.lost) return;
    const drawn = JSON.stringify([state, ui, sessions, detail]);
    if (drawn === lastDrawn) return;
    lastDrawn = drawn;
    const focused = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.id : null;
    const scroll = window.scrollY;
    const parts = [];
    if (state) {
      parts.push(statusRow(), failureCards());
      if (ui.open) parts.push(sessionDetail());
      else if (ui.tab === "sessions") parts.push(tabs(), sessionList(), phone());
      else parts.push(tabs(), checklist(), folders(), agents(), phone(), remote());
      if (ui.pairing) parts.push(pairingSheet());
      if (ui.about) parts.push(aboutSheet());
    }
    if (ui.lost) parts.push(lostSheet());
    app.replaceChildren(...parts.flat(Infinity).filter(Boolean));
    const anchor = app.querySelector('[data-anchor="agents"]');
    if (anchor) anchor.id = "agents";
    if (focused) {
      const again = app.querySelector('[data-id="' + focused + '"]');
      if (again && !again.disabled) again.focus({ preventScroll: true });
    }
    // A long command or plan is shown whole, in a box that scrolls: say so when it does.
    for (const box of app.querySelectorAll("pre.reqtext")) {
      if (box.scrollHeight > box.clientHeight + 2) box.nextElementSibling.hidden = false;
    }
    if (toBottom && ui.open) {
      toBottom = false;
      window.scrollTo(0, document.documentElement.scrollHeight);
    } else {
      window.scrollTo(0, scroll);
    }
  }

  // ── wiring ─────────────────────────────────────────
  document.addEventListener("click", () => { if (ui.menu) { ui.menu = false; render(); } });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      if (ui.menu) ui.menu = false;
      else if (ui.pairing) ui.pairing = null;
      else if (ui.about) ui.about = false;
      else if (ui.removing) ui.removing = null;
      else if (ui.stopping && !ui.stopBusy) ui.stopping = false;
      else if (ui.open) return closeSession();
      render();
    }
    // Reloading would ask the launcher for the page without a fresh ticket: keep the window as it is.
    const reload = event.key === "F5" || ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "r");
    if (reload) event.preventDefault();
  });
  document.addEventListener("contextmenu", (event) => {
    if (!(event.target instanceof Element) || !event.target.closest(".selectable")) event.preventDefault();
  });
  if (!preview) {
    window.addEventListener("pagehide", () => {
      fetch("/api/bye", { method: "POST", keepalive: true, cache: "no-store",
        headers: { "X-Ahoy-Key": KEY, "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
    });
    history.replaceState(null, "", "/");   // the one-time ticket does not stay in the address
  }

  (async () => {
    await refresh();
    if (preview) {
      if (preview.ui) Object.assign(ui, preview.ui);
      if (preview.pairing) await showPairing();
      if (preview.open) await openSession(preview.open);
      if (preview.ui) Object.assign(ui, preview.ui);
      toBottom = !!ui.open;
      render();
      window.__ahoyReady = true;   // the screenshot tool waits for this
      return;
    }
    window.__ahoyReady = true;
    setInterval(refresh, 1500);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  })();
})();
