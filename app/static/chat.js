// Clinic page + chat widget. Plain JavaScript, no build step.
// Everything from the server is inserted with textContent, never innerHTML.
(() => {
  "use strict";

  const STORAGE_KEY = "vila-aurora-conversation";
  const WEEKDAYS = [
    ["monday", "Segunda"], ["tuesday", "Terça"], ["wednesday", "Quarta"],
    ["thursday", "Quinta"], ["friday", "Sexta"], ["saturday", "Sábado"], ["sunday", "Domingo"],
  ];
  const GREETING = "Oi! Eu sou a Aurora, assistente virtual da clínica. Posso tirar dúvidas sobre serviços, preços e convênios, ou marcar sua consulta. Como posso ajudar?";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  // ---------- Clinic info (same knowledge base the assistant uses) ----------

  async function loadClinic() {
    try {
      const res = await fetch("/api/clinic");
      if (!res.ok) return;
      const data = await res.json();
      renderClinic(data);
    } catch (err) {
      console.warn("Could not load clinic info", err);
    }
  }

  function renderClinic(data) {
    const services = $("[data-services]");
    services.replaceChildren(...data.services.map((s) => {
      const card = el("article", "card");
      card.append(el("h3", null, s.name), el("span", "price", s.price), el("span", "duration", `${s.duration_minutes} min`));
      if (s.description) card.append(el("p", null, s.description));
      return card;
    }));

    const hours = $("[data-hours]");
    hours.replaceChildren(...WEEKDAYS.map(([key, label]) => {
      const intervals = data.hours[key] || [];
      const row = el("tr", intervals.length ? "" : "closed");
      row.append(el("td", null, label), el("td", null, intervals.length ? intervals.map(([a, b]) => `${a} – ${b}`).join(" · ") : "Fechado"));
      return row;
    }));

    $("[data-clinic='address']").textContent = data.clinic.address || "";
    $("[data-clinic='phone']").textContent = data.clinic.phone ? `Telefone: ${data.clinic.phone}` : "";
    $("[data-clinic='dentists']").replaceChildren(...(data.clinic.dentists || []).map((d) => el("li", null, d)));
    $("[data-plans]").replaceChildren(...(data.payment.insurance_plans || []).map((p) => el("li", null, p)));
    $("[data-plans-note]").textContent = data.payment.insurance_note || "";
    $("[data-payment]").replaceChildren(...(data.payment.methods || []).map((m) => el("li", null, m)));

    $("[data-faq]").replaceChildren(...data.faq.map((item) => {
      const details = el("details");
      details.append(el("summary", null, item.question), el("p", null, item.answer));
      return details;
    }));

    $("[data-whatsapp-demo]").hidden = !(data.features && data.features.whatsapp_demo);

    if (data.limits && data.limits.max_message_chars) {
      input.maxLength = data.limits.max_message_chars;
    }
  }

  // ---------- Chat ----------

  const panel = $("#chat-panel");
  const launcher = $(".chat-launcher");
  const log = $("[data-chat-log]");
  const form = $("[data-chat-form]");
  const input = $("#chat-input");
  const sendButton = $(".chat-send");
  const suggestions = $("[data-suggestions]");
  const statusLabel = $("[data-chat-status]");

  let conversationId = localStorage.getItem(STORAGE_KEY);
  let busy = false;
  let started = false;
  let lastMessageId = 0;   // newest stored message we have seen
  let status = "bot";
  let sendSeq = 0;         // bumps on every send, so a slow poll can't show duplicates
  let pollTimer = null;

  const cleanText = (text) => text.replace(/\*\*(.+?)\*\*/g, "$1");

  function scrollToEnd() {
    log.scrollTop = log.scrollHeight;
  }

  function addMessage(role, text) {
    const node = el("div", `msg msg-${role}`, role === "user" ? text : cleanText(text));
    log.append(node);
    scrollToEnd();
    return node;
  }

  function addBookingCard(event) {
    const card = el("div", "booking-card");
    const [y, m, d] = event.date.split("-");
    card.append(
      el("strong", null, `Consulta agendada · nº ${event.booking_id}`),
      el("div", null, event.service),
      el("div", null, `${event.weekday}, ${d}/${m}/${y} às ${event.time}`),
    );
    log.append(card);
    scrollToEnd();
  }

  function setStatus(value) {
    status = value;
    statusLabel.textContent = value === "human" ? "com um atendente humano" : "assistente virtual";
  }

  // While the chat is open, check for replies from a human agent: often when a
  // person is handling the chat, rarely otherwise (an agent can also step in).
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (panel.hidden || !conversationId) return;
    pollTimer = setTimeout(pollForReplies, status === "human" ? 4000 : 20000);
  }

  async function pollForReplies() {
    if (panel.hidden || !conversationId) return;
    if (busy || document.visibilityState !== "visible") {
      schedulePoll();
      return;
    }
    const seq = sendSeq;
    const polledId = conversationId;
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(polledId)}?after=${lastMessageId}`);
      if (res.ok) {
        const data = await res.json();
        // Drop the answer if a message was sent or a new chat started meanwhile.
        if (seq === sendSeq && polledId === conversationId && !busy) {
          // The visitor's messages and the AI's replies are already on screen
          // (they come with each send); only a staff member's replies are new.
          data.messages.forEach((m) => {
            if (m.role === "agent") addMessage(m.role, m.content);
            lastMessageId = Math.max(lastMessageId, m.id);
          });
          setStatus(data.status);
        }
      }
    } catch (err) {
      // offline for a moment: try again later
    }
    schedulePoll();
  }

  function showTyping() {
    const node = el("div", "typing");
    node.setAttribute("role", "status");
    node.append(el("span"), el("span"), el("span"), el("span", "sr-only", "Aurora está digitando…"));
    log.append(node);
    scrollToEnd();
    return node;
  }

  function setBusy(value) {
    busy = value;
    sendButton.disabled = value;
    input.readOnly = value;
  }

  async function restoreConversation() {
    if (!conversationId) return false;
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(conversationId)}`);
      if (res.status === 404) {
        forgetConversation();
        return false;
      }
      if (!res.ok) return false;
      const data = await res.json();
      if (!data.messages.length) return false;
      data.messages.forEach((m) => addMessage(m.role, m.content));
      lastMessageId = data.messages.reduce((max, m) => Math.max(max, m.id), 0);
      setStatus(data.status);
      suggestions.hidden = true;
      return true;
    } catch (err) {
      console.warn("Could not restore the conversation", err);
      return false;
    }
  }

  function forgetConversation() {
    sendSeq += 1;   // a poll still on its way belongs to the old chat
    conversationId = null;
    lastMessageId = 0;
    clearTimeout(pollTimer);
    localStorage.removeItem(STORAGE_KEY);
  }

  async function startChat() {
    if (started) return;
    started = true;
    const restored = await restoreConversation();
    if (!restored) addMessage("assistant", GREETING);
  }

  function openChat() {
    panel.hidden = false;
    launcher.setAttribute("aria-expanded", "true");
    startChat().then(() => {
      input.focus();
      schedulePoll();
    });
  }

  function closeChat() {
    panel.hidden = true;
    clearTimeout(pollTimer);
    launcher.setAttribute("aria-expanded", "false");
    launcher.focus();
  }

  function newChat() {
    forgetConversation();
    log.replaceChildren();
    setStatus("bot");
    suggestions.hidden = false;
    addMessage("assistant", GREETING);
    input.focus();
  }

  async function send(text) {
    text = text.trim();
    if (!text || busy) return;
    // On phones, only bring the keyboard back if the person was typing.
    const keepFocus = document.activeElement === input || window.matchMedia("(min-width: 801px)").matches;
    suggestions.hidden = true;
    sendSeq += 1;
    addMessage("user", text);
    input.value = "";
    autoGrow();
    setBusy(true);
    const typing = showTyping();
    try {
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conversation_id: conversationId, message: text }),
      });
      const data = await res.json().catch(() => ({}));
      typing.remove();
      if (!res.ok) {
        const detail = typeof data.detail === "string" ? data.detail : "Não foi possível enviar a mensagem.";
        addMessage("error", detail);
        return;
      }
      if (data.conversation_id) {
        conversationId = data.conversation_id;
        localStorage.setItem(STORAGE_KEY, conversationId);
      }
      (data.events || []).filter((e) => e.type === "booking").forEach(addBookingCard);
      if (data.reply) {
        addMessage("assistant", data.reply);
      } else if (data.status === "human") {
        addMessage("note", "Mensagem enviada. Um atendente vai responder por aqui.");
      }
      setStatus(data.status);
    } catch (err) {
      typing.remove();
      addMessage("error", "Sem conexão com o servidor. Tente de novo.");
    } finally {
      setBusy(false);
      if (keepFocus) input.focus();
      schedulePoll();
    }
  }

  function autoGrow() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
  }

  $$("[data-open-chat]").forEach((button) => button.addEventListener("click", openChat));
  $("[data-close-chat]").addEventListener("click", closeChat);
  $("[data-new-chat]").addEventListener("click", newChat);
  $$("button", suggestions).forEach((button) => button.addEventListener("click", () => send(button.textContent)));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    send(input.value);
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send(input.value);
    }
  });
  input.addEventListener("input", autoGrow);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !panel.hidden) closeChat();
  });

  loadClinic();
})();
