// Admin panel. Plain JavaScript; everything from the server is shown with textContent.
(() => {
  "use strict";

  const WEEKDAYS = [
    ["monday", "Segunda"], ["tuesday", "Terça"], ["wednesday", "Quarta"], ["thursday", "Quinta"],
    ["friday", "Sexta"], ["saturday", "Sábado"], ["sunday", "Domingo"],
  ];
  const WEEKDAY_SHORT = ["Domingo", "Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado"];
  const STATUS_LABEL = { bot: "Com a IA", human: "Com atendente" };
  const BOOKING_STATUS = { confirmed: "Confirmada", cancelled: "Cancelada", expired: "Expirada (demo)" };
  const POLL_MS = 5000;

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  };

  let timeZone = "America/Sao_Paulo";
  let filter = "";
  let bookingScope = "upcoming";
  let currentId = null;
  let lastDetailKey = "";
  let lastListKey = "";
  let kbData = null;
  let kbDirty = false;
  let pollTimer = null;
  const drafts = new Map();           // unsent reply text per conversation
  const rowSource = new WeakMap();    // editor row -> the object it was filled from

  // ---------- API ----------

  class AuthError extends Error {}

  async function api(path, options = {}) {
    // The server refuses changes without this header (a form on another site can't send it).
    const init = { credentials: "same-origin", ...options, headers: { "X-Requested-With": "admin-panel" } };
    if (init.body !== undefined && typeof init.body !== "string") {
      init.body = JSON.stringify(init.body);
      init.headers["Content-Type"] = "application/json";
    }
    const res = await fetch(path, init);
    const data = await res.json().catch(() => ({}));
    if (res.status === 401) {
      showLogin();
      throw new AuthError(data.detail || "Faça login.");
    }
    if (!res.ok) {
      const detail = typeof data.detail === "string" ? data.detail : "Algo deu errado. Tente de novo.";
      throw new Error(detail);
    }
    return data;
  }

  // ---------- formatting ----------

  function formatDateTime(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleString("pt-BR", { timeZone, day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
  }

  function formatLocalSlot(text) {
    // "YYYY-MM-DDTHH:MM" in clinic time
    const [d, t] = text.split("T");
    const [y, m, day] = d.split("-").map(Number);
    const weekday = WEEKDAY_SHORT[new Date(Date.UTC(y, m - 1, day)).getUTCDay()];
    return { date: `${weekday}, ${String(day).padStart(2, "0")}/${String(m).padStart(2, "0")}/${y}`, time: t };
  }

  function formatPhone(digits) {
    if (!digits) return "";
    const m = digits.match(/^(\d{2})(\d{4,5})(\d{4})$/);
    return m ? `(${m[1]}) ${m[2]}-${m[3]}` : digits;
  }

  const shortId = (id) => id.slice(0, 6);
  const channelLabel = (c) => (c === "whatsapp" ? "WhatsApp" : "Site");

  // ---------- views ----------

  function showLogin(hint) {
    stopPolling();
    $("[data-view='panel']").hidden = true;
    $("[data-view='login']").hidden = false;
    if (hint) $("[data-login-hint]").textContent = hint;
    $("#admin-password").focus();
  }

  function showPanel() {
    $("[data-view='login']").hidden = true;
    $("[data-view='panel']").hidden = false;
    refreshAll();
    startPolling();
  }

  async function init() {
    try {
      const session = await api("/api/admin/session");
      timeZone = session.timezone || timeZone;
      if (!session.enabled) {
        showLogin("O painel está desativado. Defina ADMIN_PASSWORD no arquivo .env e reinicie o servidor.");
        $("[data-login-form] button").disabled = true;
        return;
      }
      if (session.authenticated) showPanel();
      else showLogin();
    } catch (err) {
      showLogin("Não foi possível falar com o servidor.");
    }
  }

  $("[data-login-form]").addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = $("[data-login-error]");
    error.textContent = "";
    try {
      await api("/api/admin/login", { method: "POST", body: { password: $("#admin-password").value } });
      $("#admin-password").value = "";
      showPanel();
    } catch (err) {
      error.textContent = err.message;
    }
  });

  $("[data-logout]").addEventListener("click", async () => {
    if (kbDirty && !confirm("Há mudanças não salvas nas respostas. Sair mesmo assim?")) return;
    await api("/api/admin/logout", { method: "POST" }).catch(() => {});
    kbDirty = false;
    showLogin();
  });

  // ---------- tabs ----------

  function activeTab() {
    return $("[role='tab'][aria-selected='true']").dataset.tab;
  }

  $$("[role='tab']").forEach((tab) => tab.addEventListener("click", () => {
    $$("[role='tab']").forEach((t) => t.setAttribute("aria-selected", String(t === tab)));
    $$("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== tab.dataset.tab; });
    if (tab.dataset.tab === "bookings") loadBookings();
    if (tab.dataset.tab === "knowledge" && !kbDirty) loadKnowledge();
  }));

  // ---------- polling ----------

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(() => {
      if (document.visibilityState !== "visible") return;
      refreshSummary();
      if (activeTab() === "conversations") {
        refreshList();
        if (currentId) refreshDetail();
      }
    }, POLL_MS);
  }

  function stopPolling() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = null;
  }

  function refreshAll() {
    refreshSummary();
    refreshList();
    if (currentId) refreshDetail();
  }

  async function refreshSummary() {
    try {
      const s = await api("/api/admin/summary");
      $("[data-stat='open_handoffs']").textContent = s.open_handoffs;
      $(".stat-alert").classList.toggle("has-alert", s.open_handoffs > 0);
      $("[data-stat='upcoming_bookings']").textContent = s.upcoming_bookings;
      $("[data-stat='conversations_today']").textContent = s.conversations_today;
      $("[data-stat='messages_today']").textContent = `${s.messages_today} / ${s.daily_message_limit}`;
    } catch (err) {
      if (!(err instanceof AuthError)) console.warn(err);
    }
  }

  // ---------- conversations ----------

  $$("[data-filter]").forEach((chip) => chip.addEventListener("click", () => {
    filter = chip.dataset.filter;
    $$("[data-filter]").forEach((c) => c.setAttribute("aria-pressed", String(c === chip)));
    refreshList();
  }));

  async function refreshList() {
    let items;
    try {
      items = await api(`/api/admin/conversations${filter ? `?status=${filter}` : ""}`);
    } catch (err) {
      return;
    }
    // Redraw only when something changed, so a click isn't lost to a redraw.
    const key = `${filter}|${currentId}|${JSON.stringify(items)}`;
    if (key === lastListKey) return;
    lastListKey = key;
    const list = $("[data-convo-list]");
    const focusedId = list.contains(document.activeElement) ? document.activeElement.dataset.id : null;
    $("[data-convo-empty]").hidden = items.length > 0;
    list.replaceChildren(...items.map((c) => {
      const li = el("li");
      const button = el("button");
      button.type = "button";
      button.dataset.id = c.id;
      if (c.id === currentId) button.setAttribute("aria-current", "true");
      const top = el("div", "convo-top");
      const title = el("strong", null, `${channelLabel(c.channel)} · #${shortId(c.id)}`);
      top.append(title, el("span", `badge badge-${c.status}`, c.open_handoff ? "Aguardando" : STATUS_LABEL[c.status]));
      const who = c.last_role === "user" ? "Paciente: " : c.last_role === "agent" ? "Você: " : "IA: ";
      button.append(top, el("span", "convo-preview", c.last_message ? who + c.last_message : ""), el("span", "convo-time", formatDateTime(c.updated_at)));
      button.addEventListener("click", () => openConversation(c.id));
      li.append(button);
      return li;
    }));
    if (focusedId) $$("[data-convo-list] button").find((b) => b.dataset.id === focusedId)?.focus();
  }

  function openConversation(id) {
    if (id === currentId) return;
    const input = $("#reply-input");
    if (currentId) drafts.set(currentId, input.value);
    input.value = drafts.get(id) || "";
    currentId = id;
    lastDetailKey = "";
    // Hide the old chat until the new one arrives, so no button acts on the wrong one.
    $("[data-detail-body]").hidden = true;
    $("[data-detail-empty]").hidden = false;
    $("[data-detail-empty] p").textContent = "Carregando a conversa…";
    $$("[data-convo-list] button").forEach((b) => b.removeAttribute("aria-current"));
    refreshList();
    refreshDetail();
  }

  async function refreshDetail() {
    const id = currentId;
    let c;
    try {
      c = await api(`/api/admin/conversations/${encodeURIComponent(id)}`);
    } catch (err) {
      if (!(err instanceof AuthError)) console.warn(err);
      return;
    }
    if (id !== currentId) return;
    const last = c.messages.length ? c.messages[c.messages.length - 1].id : 0;
    const key = `${c.id}:${last}:${c.status}:${c.bookings.map((b) => b.status).join(",")}`;
    if (key === lastDetailKey) return;
    const switched = !lastDetailKey.startsWith(`${c.id}:`);
    lastDetailKey = key;

    $("[data-detail-empty]").hidden = true;
    $("[data-detail-body]").hidden = false;
    // On narrow screens the chat sits below the list: bring it into view.
    if (switched && window.matchMedia("(max-width: 900px)").matches) {
      $("[data-convo-detail]").scrollIntoView({ behavior: "smooth", block: "start" });
    }
    $("[data-detail-title]").textContent = `${channelLabel(c.channel)} · conversa #${shortId(c.id)}`;
    $("[data-detail-meta]").textContent = [
      c.contact,
      STATUS_LABEL[c.status],
      `${c.user_message_count} mensagem(ns) do paciente`,
      `início ${formatDateTime(c.created_at)}`,
    ].filter(Boolean).join(" · ");
    $("#reply-input").placeholder = c.channel === "whatsapp"
      ? "Responder pelo WhatsApp… (a IA para de responder nesta conversa)"
      : "Responder como atendente… (a IA para de responder nesta conversa)";
    $("[data-take-over]").hidden = c.status === "human";
    $("[data-return-bot]").hidden = c.status !== "human";

    const open = c.handoffs.filter((h) => h.status === "open");
    const banner = $("[data-handoff-banner]");
    banner.hidden = open.length === 0;
    if (open.length) banner.textContent = `A IA pediu um atendente: ${open[open.length - 1].reason}`;

    const log = $("[data-detail-log]");
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    log.replaceChildren(...c.messages.map((m) => {
      const role = m.role === "note" ? "note" : m.role;
      // The AI may write **bold**; show it as plain text, like the site's chat does.
      const text = role === "assistant" ? m.content.replace(/\*\*(.+?)\*\*/g, "$1") : m.content;
      const node = el("div", `msg msg-${role}`, text);
      if (role !== "note") node.append(el("span", "msg-time", formatDateTime(m.created_at)));
      return node;
    }));
    if (atBottom || switched) log.scrollTop = log.scrollHeight;

    const bookingsBox = $("[data-detail-bookings]");
    bookingsBox.hidden = c.bookings.length === 0;
    bookingsBox.replaceChildren(el("strong", null, "Agendamentos desta conversa: "), ...c.bookings.map((b) => {
      const slot = formatLocalSlot(b.start_at);
      return el("div", null, `nº ${b.id} · ${b.service_name} · ${slot.date} às ${slot.time} · ${b.patient_name} · ${BOOKING_STATUS[b.status] || b.status}`);
    }));
  }

  async function conversationAction(path) {
    if (!currentId || $("[data-detail-body]").hidden) return;
    try {
      await api(`/api/admin/conversations/${encodeURIComponent(currentId)}/${path}`, { method: "POST" });
      lastDetailKey = "";
      refreshAll();
    } catch (err) {
      if (!(err instanceof AuthError)) alert(err.message);
    }
  }

  $("[data-take-over]").addEventListener("click", () => conversationAction("take-over"));
  $("[data-return-bot]").addEventListener("click", () => conversationAction("return-to-bot"));

  $("[data-reply-form]").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("#reply-input");
    const text = input.value.trim();
    const id = currentId;
    if (!text || !id || $("[data-detail-body]").hidden) return;
    const button = $("[data-reply-form] button");
    button.disabled = true;
    try {
      await api(`/api/admin/conversations/${encodeURIComponent(id)}/reply`, { method: "POST", body: { text } });
      drafts.delete(id);
      if (id === currentId) input.value = "";
      lastDetailKey = "";
      refreshAll();
    } catch (err) {
      if (!(err instanceof AuthError)) alert(err.message);
    } finally {
      button.disabled = false;
      input.focus();
    }
  });

  $("#reply-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) $("[data-reply-form]").requestSubmit();
  });

  // ---------- bookings ----------

  $$("[data-scope]").forEach((chip) => chip.addEventListener("click", () => {
    bookingScope = chip.dataset.scope;
    $$("[data-scope]").forEach((c) => c.setAttribute("aria-pressed", String(c === chip)));
    loadBookings();
  }));

  async function loadBookings() {
    let items;
    try {
      items = await api(`/api/admin/bookings?scope=${bookingScope}`);
    } catch (err) {
      return;
    }
    const box = $("[data-bookings]");
    $("[data-bookings-empty]").hidden = items.length > 0;
    const groups = new Map();
    items.forEach((b) => {
      const day = b.start_at.slice(0, 10);
      if (!groups.has(day)) groups.set(day, []);
      groups.get(day).push(b);
    });
    box.replaceChildren(...Array.from(groups.entries()).map(([day, list]) => {
      const group = el("section", "day-group");
      group.append(el("h3", null, formatLocalSlot(`${day}T00:00`).date));
      const table = el("table", "table");
      const head = el("tr");
      ["Horário", "Paciente", "Telefone", "Serviço", "Situação", ""].forEach((h) => head.append(el("th", null, h)));
      table.append(head);
      list.forEach((b) => {
        const row = el("tr");
        const status = el("td");
        status.append(el("span", `badge badge-${b.status}`, BOOKING_STATUS[b.status] || b.status));
        const actions = el("td");
        if (b.status === "confirmed") {
          const cancel = el("button", "link-button danger", "Cancelar");
          cancel.type = "button";
          cancel.addEventListener("click", () => cancelBooking(b));
          actions.append(cancel);
        }
        row.append(
          el("td", "num", `${b.start_at.slice(11)}–${b.end_at.slice(11)}`),
          el("td", null, b.patient_name),
          el("td", "num", formatPhone(b.phone)),
          el("td", null, b.service_name),
          status,
          actions,
        );
        table.append(row);
      });
      const scroller = el("div", "table-scroll");
      scroller.append(table);
      group.append(scroller);
      return group;
    }));
  }

  async function cancelBooking(b) {
    const slot = formatLocalSlot(b.start_at);
    if (!confirm(`Cancelar a consulta de ${b.patient_name} (${b.service_name}), ${slot.date} às ${slot.time}?`)) return;
    try {
      await api(`/api/admin/bookings/${b.id}/cancel`, { method: "POST" });
      loadBookings();
      refreshSummary();
    } catch (err) {
      if (!(err instanceof AuthError)) alert(err.message);
    }
  }

  // ---------- knowledge base editor ----------

  const form = $("[data-kb-form]");
  const saveStatus = $("[data-save-status]");

  function getPath(obj, path) {
    return path.split(".").reduce((o, k) => (o == null ? undefined : o[k]), obj);
  }

  function setPath(obj, path, value) {
    const keys = path.split(".");
    let o = obj;
    keys.slice(0, -1).forEach((k) => { if (typeof o[k] !== "object" || o[k] === null) o[k] = {}; o = o[k]; });
    o[keys[keys.length - 1]] = value;
  }

  function setStatus(text, kind = "") {
    saveStatus.textContent = text;
    saveStatus.className = `save-status ${kind}`;
  }

  async function loadKnowledge() {
    try {
      kbData = await api("/api/admin/knowledge");
    } catch (err) {
      if (!(err instanceof AuthError)) setStatus(err.message, "error");
      return;
    }
    fillKnowledge(kbData);
    kbDirty = false;
    setStatus("");
  }

  function fillKnowledge(kb) {
    $$("[data-kb]", form).forEach((input) => { input.value = getPath(kb, input.dataset.kb) ?? ""; });
    $$("[data-kb-lines]", form).forEach((input) => { input.value = (getPath(kb, input.dataset.kbLines) || []).join("\n"); });
    $$("[data-kb-number]", form).forEach((input) => { input.value = getPath(kb, input.dataset.kbNumber) ?? ""; });

    const hoursBox = $("[data-hours-inputs]");
    hoursBox.replaceChildren(...WEEKDAYS.map(([key, label]) => {
      const wrap = el("label", null, label);
      const input = el("input");
      input.dataset.weekday = key;
      input.placeholder = "Fechado";
      input.value = (kb.hours.weekly[key] || []).map(([a, b]) => `${a}-${b}`).join(", ");
      wrap.append(input);
      return wrap;
    }));

    const services = $("[data-services-editor]");
    services.replaceChildren(...kb.services.map((s) => serviceRow(s)));
    const faq = $("[data-faq-editor]");
    faq.replaceChildren(...kb.faq.map((f) => faqRow(f)));
  }

  function serviceRow(service) {
    const row = $("#service-row").content.firstElementChild.cloneNode(true);
    rowSource.set(row, service);
    row.dataset.id = service.id || "";
    $$("[data-field]", row).forEach((input) => { input.value = service[input.dataset.field] ?? ""; });
    $("[data-field-id]", row).textContent = service.id ? `id: ${service.id}` : "novo serviço";
    $("[data-remove]", row).addEventListener("click", () => { row.remove(); markDirty(); });
    return row;
  }

  function faqRow(item) {
    const row = $("#faq-row").content.firstElementChild.cloneNode(true);
    rowSource.set(row, item);
    $$("[data-field]", row).forEach((input) => { input.value = item[input.dataset.field] ?? ""; });
    $("[data-remove]", row).addEventListener("click", () => { row.remove(); markDirty(); });
    return row;
  }

  $("[data-add-service]").addEventListener("click", () => {
    const row = serviceRow({ duration_minutes: 30 });
    $("[data-services-editor]").append(row);
    $("[data-field='name']", row).focus();
    markDirty();
  });

  $("[data-add-faq]").addEventListener("click", () => {
    const row = faqRow({});
    $("[data-faq-editor]").append(row);
    $("[data-field='question']", row).focus();
    markDirty();
  });

  function markDirty() {
    kbDirty = true;
    setStatus("Mudanças não salvas.");
  }

  form.addEventListener("input", markDirty);

  function slugify(text) {
    return text.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase()
      .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "servico";
  }

  const lines = (text) => text.split("\n").map((l) => l.trim()).filter(Boolean);

  function collectKnowledge() {
    const kb = structuredClone(kbData);
    const problems = [];
    $$(".input-error", form).forEach((i) => i.classList.remove("input-error"));
    const flag = (input, message) => { input.classList.add("input-error"); problems.push(message); };

    $$("[data-kb]", form).forEach((input) => setPath(kb, input.dataset.kb, input.value.trim()));
    $$("[data-kb-lines]", form).forEach((input) => setPath(kb, input.dataset.kbLines, lines(input.value)));
    $$("[data-kb-number]", form).forEach((input) => {
      const n = Number(input.value);
      if (!Number.isInteger(n)) flag(input, "Use números inteiros nos campos de horário.");
      setPath(kb, input.dataset.kbNumber, n);
    });
    if (!kb.clinic.name) flag($("[data-kb='clinic.name']", form), "O nome da clínica é obrigatório.");

    kb.hours.weekly = {};
    $$("[data-weekday]", form).forEach((input) => {
      const text = input.value.trim();
      const intervals = [];
      if (text) {
        text.split(",").forEach((part) => {
          const m = part.trim().match(/^(\d{2}:\d{2})\s*[-–]\s*(\d{2}:\d{2})$/);
          if (m) intervals.push([m[1], m[2]]);
          else flag(input, `Horário inválido em ${input.parentElement.firstChild.textContent}: use 08:00-12:00.`);
        });
      }
      kb.hours.weekly[input.dataset.weekday] = intervals;
    });

    // Existing ids stay as they are; new services get an id no other row uses.
    const usedIds = new Set($$(".service-row", form).map((row) => row.dataset.id).filter(Boolean));
    kb.services = $$(".service-row", form).map((row) => {
      const get = (f) => $(`[data-field='${f}']`, row);
      const name = get("name").value.trim();
      const duration = Number(get("duration_minutes").value);
      const price = get("price").value.trim();
      if (!name) flag(get("name"), "Todo serviço precisa de um nome.");
      if (!Number.isInteger(duration) || duration < 5 || duration > 480) flag(get("duration_minutes"), "A duração precisa ser de 5 a 480 minutos.");
      if (!price) flag(get("price"), "Todo serviço precisa de um preço.");
      let id = row.dataset.id;
      if (!id) {
        const base = slugify(name);
        id = base;
        for (let i = 2; usedIds.has(id); i += 1) id = `${base}-${i}`;
        usedIds.add(id);
      }
      const source = structuredClone(rowSource.get(row) || {});
      return { ...source, id, name, duration_minutes: duration, price, description: get("description").value.trim() };
    });
    if (!kb.services.length) problems.push("Cadastre pelo menos um serviço.");

    kb.faq = $$("[data-faq-editor] .editor-row", form).map((row) => {
      const q = $("[data-field='question']", row);
      const a = $("[data-field='answer']", row);
      if (!q.value.trim()) flag(q, "Toda pergunta frequente precisa do texto da pergunta.");
      if (!a.value.trim()) flag(a, "Toda pergunta frequente precisa de uma resposta.");
      const source = structuredClone(rowSource.get(row) || {});
      return { ...source, question: q.value.trim(), answer: a.value.trim() };
    });

    return { kb, problems: Array.from(new Set(problems)) };
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!kbData) return;
    const { kb, problems } = collectKnowledge();
    if (problems.length) {
      setStatus(problems.join(" "), "error");
      $(".input-error", form)?.focus();
      return;
    }
    setStatus("Salvando…");
    try {
      await api("/api/admin/knowledge", { method: "PUT", body: kb });
      kbData = kb;
      kbDirty = false;
      fillKnowledge(kbData);
      setStatus("Salvo. A assistente já usa as novas informações.", "ok");
    } catch (err) {
      if (!(err instanceof AuthError)) setStatus(err.message, "error");
    }
  });

  $("[data-kb-reset]").addEventListener("click", () => {
    if (kbDirty && !confirm("Descartar as mudanças não salvas?")) return;
    loadKnowledge();
  });

  window.addEventListener("beforeunload", (event) => {
    if (kbDirty) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  init();
})();
