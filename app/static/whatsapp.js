// WhatsApp simulator. Plain JavaScript; server text is shown with textContent only.
(() => {
  "use strict";

  const KEY = "vila-aurora-whatsapp-demo";
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const log = $("[data-log]");
  const form = $("[data-form]");
  const input = $("#wa-input");
  const sendButton = $(".wa-send");
  const presence = $("[data-presence]");
  const suggestions = $("[data-suggestions]");

  let state = loadState();
  let busy = false;
  let sendSeq = 0;      // bumps on every send and restart, so late answers are dropped
  let pollTimer = null;

  // ---------- saved state (secret session + chat) ----------

  function newSession() {
    // A random secret: it keys this visitor's simulated chat on the server.
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
  }

  function freshState() {
    return { session: newSession(), conversationId: null, lastMessageId: 0, status: "bot" };
  }

  function loadState() {
    try {
      const saved = JSON.parse(localStorage.getItem(KEY) || "{}");
      if (/^[0-9a-f]{32}$/.test(saved.session || "")) return { ...freshState(), ...saved };
    } catch (err) { /* start fresh */ }
    return freshState();
  }

  // Same rule as the server: +55 (00) 9xxxx-xxxx. Area code 00 doesn't exist.
  function fakeNumber(session) {
    return `55009${String(parseInt(session.slice(0, 8), 16) % 100000000).padStart(8, "0")}`;
  }

  function saveState() {
    localStorage.setItem(KEY, JSON.stringify(state));
  }

  function formatNumber(n) {
    const m = n.match(/^55(\d{2})(\d{5})(\d{4})$/);
    return m ? `+55 (${m[1]}) ${m[2]}-${m[3]}` : `+${n}`;
  }

  // ---------- messages ----------

  // Stored replies are in the AI's own style: convert like the server does
  // before sending to WhatsApp (**bold** -> *bold*, no headings).
  function toWhatsAppText(text) {
    return text.replace(/\*\*([\s\S]+?)\*\*/g, "*$1*").replace(/^#{1,6}\s+/gm, "").trim();
  }

  // WhatsApp-style *bold*, built from text nodes (never innerHTML).
  function appendFormatted(node, text) {
    toWhatsAppText(text).split(/(\*[^*\n]+\*)/g).forEach((piece) => {
      if (/^\*[^*\n]+\*$/.test(piece)) {
        const strong = document.createElement("strong");
        strong.textContent = piece.slice(1, -1);
        node.append(strong);
      } else if (piece) {
        node.append(document.createTextNode(piece));
      }
    });
  }

  function timeLabel(iso) {
    const date = iso ? new Date(iso) : new Date();
    return date.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  }

  function addMessage(role, text, iso) {
    const bubble = document.createElement("div");
    bubble.className = `wa-msg ${role === "user" ? "wa-out" : "wa-in"}`;
    if (role === "agent") {
      const label = document.createElement("span");
      label.className = "wa-agent-label";
      label.textContent = "Atendente da clínica";
      bubble.append(label);
    }
    appendFormatted(bubble, text);
    const time = document.createElement("time");
    time.textContent = timeLabel(iso);
    bubble.append(time);
    log.append(bubble);
    log.scrollTop = log.scrollHeight;
  }

  function addError(text) {
    const node = document.createElement("p");
    node.className = "wa-error";
    node.textContent = text;
    log.append(node);
    log.scrollTop = log.scrollHeight;
  }

  function setBusy(value) {
    busy = value;
    sendButton.disabled = value;
    presence.textContent = value ? "digitando…" : "conta comercial";
  }

  // ---------- server ----------

  async function restore() {
    if (!state.conversationId) return;
    const seq = sendSeq;
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(state.conversationId)}`);
      if (!res.ok || seq !== sendSeq) return;
      const data = await res.json();
      if (seq !== sendSeq) return;
      data.messages.forEach((m) => addMessage(m.role, m.content, m.created_at));
      state.lastMessageId = data.messages.reduce((max, m) => Math.max(max, m.id), 0);
      state.status = data.status;
      if (data.messages.length) suggestions.hidden = true;
    } catch (err) { /* offline: show an empty chat */ }
  }

  async function send(text) {
    text = text.trim();
    if (!text || busy) return;
    sendSeq += 1;
    suggestions.hidden = true;
    addMessage("user", text);
    input.value = "";
    autoGrow();
    setBusy(true);
    try {
      const res = await fetch("/api/whatsapp-demo/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session: state.session, message: text }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.status === 404) {
        addError("A simulação do WhatsApp está desligada neste servidor.");
        return;
      }
      if (!res.ok) {
        addError(typeof data.detail === "string" ? data.detail : "Não foi possível enviar. Tente de novo.");
        return;
      }
      (data.replies || []).forEach((reply) => addMessage("assistant", reply));
      if (data.conversation_id && data.conversation_id !== state.conversationId) {
        state.conversationId = data.conversation_id;   // a new chat started
        state.lastMessageId = 0;
      }
      state.status = data.status || "bot";
      saveState();
    } catch (err) {
      addError("Sem conexão com o servidor. Tente de novo.");
    } finally {
      setBusy(false);
      schedulePoll();
    }
  }

  // A person from the clinic can reply from the panel: check for it.
  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!state.conversationId) return;
    pollTimer = setTimeout(poll, state.status === "human" ? 4000 : 20000);
  }

  async function poll() {
    if (busy || document.visibilityState !== "visible" || !state.conversationId) {
      schedulePoll();
      return;
    }
    const seq = sendSeq;
    const polledId = state.conversationId;
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(polledId)}?after=${state.lastMessageId}`);
      if (res.ok) {
        const data = await res.json();
        if (seq === sendSeq && polledId === state.conversationId && !busy) {
          // Patient messages and AI replies are already on screen (they come
          // with each send); only replies from the clinic's staff are new.
          data.messages.forEach((m) => {
            if (m.role === "agent") addMessage(m.role, m.content, m.created_at);
            state.lastMessageId = Math.max(state.lastMessageId, m.id);
          });
          state.status = data.status;
          saveState();
        }
      }
    } catch (err) { /* try again later */ }
    schedulePoll();
  }

  // ---------- events ----------

  function autoGrow() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
  }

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
  $$("button", suggestions).forEach((b) => b.addEventListener("click", () => send(b.textContent)));

  $("[data-restart]").addEventListener("click", () => {
    if (busy) return;
    sendSeq += 1;
    clearTimeout(pollTimer);
    state = freshState();
    saveState();
    $$(".wa-msg, .wa-error", log).forEach((n) => n.remove());
    suggestions.hidden = false;
    $("[data-number]").textContent = formatNumber(fakeNumber(state.session));
    input.focus();
  });

  $("[data-number]").textContent = formatNumber(fakeNumber(state.session));
  saveState();
  restore().then(schedulePoll);
})();
