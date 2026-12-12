// SPDX-License-Identifier: AGPL-3.0-only
// The Ahoy window. It shows what /api/status says and calls a few actions; all decisions are made
// by the launcher (ahoy_launcher.control). Every element is built with createElement/textContent:
// folder names and log lines are data, never markup.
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
  const ui = {
    menu: false, about: false, removing: null, checklist: false, pairing: null, pairingBase: 0,
    trouble: false, copied: null, lost: false, busy: {},
  };

  async function refresh() {
    try {
      state = await api("/api/status");
      failures = 0;
      ui.lost = false;
      if (ui.pairing && ui.pairing.ok && state.phone.connected > ui.pairingBase) closePairing();
    } catch (error) {
      failures += 1;
      if (failures >= 3) ui.lost = true;
    }
    render();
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
      item("m-logs", t("menu_logs"), openLogs),
      item("m-gs", t("menu_getting_started"), () => { ui.menu = false; ui.checklist = true; render(); window.scrollTo(0, 0); }),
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
        agent.bundled ? h("p", { class: "command-hint" }, t("agent_bundled")) : null,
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
    const drawn = JSON.stringify([state, ui]);
    if (drawn === lastDrawn) return;
    lastDrawn = drawn;
    const focused = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.id : null;
    const scroll = window.scrollY;
    const parts = [];
    if (state) {
      parts.push(statusRow(), failureCards(), checklist(), folders(), agents(), phone());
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
    window.scrollTo(0, scroll);
  }

  // ── wiring ─────────────────────────────────────────
  document.addEventListener("click", () => { if (ui.menu) { ui.menu = false; render(); } });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      if (ui.menu) ui.menu = false;
      else if (ui.pairing) ui.pairing = null;
      else if (ui.about) ui.about = false;
      else if (ui.removing) ui.removing = null;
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
      render();
      window.__ahoyReady = true;   // the screenshot tool waits for this
      return;
    }
    window.__ahoyReady = true;
    setInterval(refresh, 1500);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
  })();
})();
