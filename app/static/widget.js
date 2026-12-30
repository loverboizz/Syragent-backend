/**
 * AI Service Agent - Embeddable Chat Widget
 * Pure JavaScript, no external dependencies.
 *
 * Usage:
 * <script src="http://localhost:8000/widget.js" data-service="s0257"></script>
 */

(function () {
  // Prevent duplicate initialization
  if (window.__AI_AGENT_WIDGET_LOADED__) return;
  window.__AI_AGENT_WIDGET_LOADED__ = true;

  // Capture currentScript synchronously BEFORE DOMContentLoaded (defer scripts have currentScript=null later)
  const initialScript = document.currentScript || null;

  function initWidget() {
    // 1. Detect configuration from the current script tag
    const currentScript =
      initialScript ||
      document.currentScript ||
      document.querySelector("script[data-service]") ||
      document.querySelector("script[src*='widget.js']");

    const serviceCode = (currentScript ? currentScript.getAttribute("data-service") || "s0257" : "s0257").trim();
    const encodedServiceCode = encodeURIComponent(serviceCode);

    // Compute API base URL (strip trailing slashes)
    let apiBase = currentScript ? currentScript.getAttribute("data-api") : null;
    if (!apiBase && currentScript && currentScript.src) {
      try {
        const parsed = new URL(currentScript.src);
        apiBase = `${parsed.protocol}//${parsed.host}`;
      } catch (e) {
        apiBase = "http://localhost:8000";
      }
    }
    if (!apiBase) apiBase = "http://localhost:8000";
    apiBase = String(apiBase).replace(/\/+$/, "");

    // 2. Inject CSS Styles
    const styleEl = document.createElement("style");
    styleEl.textContent = `
      .ai-widget-container {
        --ai-primary: #0284c7;
        --ai-primary-hover: #0369a1;
        position: fixed;
        bottom: 24px;
        right: 24px;
        z-index: 9999999;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        line-height: 1.5;
      }
      .ai-widget-container.pos-left {
        left: 24px;
        right: auto;
      }
      .ai-widget-window.pos-left {
        left: 24px;
        right: auto;
        transform-origin: bottom left;
      }
      
      .ai-widget-button {
        width: 60px;
        height: 60px;
        border-radius: 50%;
        background: var(--ai-primary);
        color: #ffffff;
        border: none;
        cursor: pointer;
        box-shadow: 0 4px 20px rgba(0, 0, 0, 0.25);
        display: flex;
        align-items: center;
        justify-content: center;
        transition: all 0.3s cubic-bezier(0.25, 0.8, 0.25, 1);
        outline: none;
      }
      .ai-widget-button:hover {
        transform: scale(1.08);
        background: var(--ai-primary-hover);
        box-shadow: 0 6px 24px rgba(0, 0, 0, 0.35);
      }
      .ai-widget-button svg {
        width: 30px;
        height: 30px;
        fill: currentColor;
        transition: transform 0.3s ease;
      }

      .ai-widget-window {
        position: fixed;
        bottom: 96px;
        right: 24px;
        width: 380px;
        height: 580px;
        max-width: calc(100vw - 32px);
        max-height: calc(100vh - 120px);
        background: #ffffff;
        border-radius: 16px;
        box-shadow: 0 10px 40px rgba(0, 0, 0, 0.18);
        display: flex;
        flex-direction: column;
        overflow: hidden;
        transition: all 0.3s cubic-bezier(0.16, 1, 0.3, 1);
        transform-origin: bottom right;
        opacity: 0;
        pointer-events: none;
        transform: scale(0.85) translateY(20px);
        border: 1px solid #e2e8f0;
        z-index: 9999999;
      }

      .ai-widget-window.open {
        opacity: 1;
        pointer-events: auto;
        transform: scale(1) translateY(0);
      }

      .ai-widget-header {
        background: var(--ai-primary);
        color: #ffffff;
        padding: 16px 20px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        border-bottom: 1px solid rgba(255, 255, 255, 0.15);
      }
      .ai-widget-header-title {
        display: flex;
        align-items: center;
        gap: 10px;
      }
      .ai-widget-avatar {
        width: 38px;
        height: 38px;
        border-radius: 50%;
        background: rgba(255, 255, 255, 0.22);
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 20px;
        overflow: hidden;
        flex-shrink: 0;
      }
      .ai-widget-avatar img {
        width: 100%;
        height: 100%;
        object-fit: cover;
        border-radius: 50%;
      }
      .ai-widget-name {
        font-weight: 700;
        font-size: 15px;
        color: #ffffff;
      }
      .ai-widget-status {
        font-size: 11px;
        color: rgba(255, 255, 255, 0.85);
        display: flex;
        align-items: center;
        gap: 5px;
      }
      .ai-widget-status::before {
        content: '';
        width: 7px;
        height: 7px;
        border-radius: 50%;
        background: #10b981;
        display: inline-block;
      }
      .ai-widget-header-actions {
        display: flex;
        align-items: center;
        gap: 4px;
      }
      .ai-widget-icon-btn,
      .ai-widget-close {
        background: transparent;
        border: none;
        color: #ffffff;
        cursor: pointer;
        font-size: 20px;
        width: 30px;
        height: 30px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        border-radius: 6px;
        opacity: 0.85;
        transition: opacity 0.2s, background 0.2s;
      }
      .ai-widget-icon-btn:hover,
      .ai-widget-close:hover {
        opacity: 1;
        background: rgba(255, 255, 255, 0.16);
      }
      .ai-widget-icon-btn svg {
        width: 16px;
        height: 16px;
        stroke: currentColor;
        fill: none;
        stroke-width: 2;
        stroke-linecap: round;
        stroke-linejoin: round;
      }

      .ai-widget-body {
        flex: 1;
        padding: 16px;
        overflow-y: auto;
        background: #f8fafc;
        display: flex;
        flex-direction: column;
        gap: 12px;
      }

      .ai-msg {
        max-width: 85%;
        padding: 12px 16px;
        border-radius: 14px;
        font-size: 13.5px;
        line-height: 1.55;
        word-break: break-word;
      }
      .ai-msg-bot {
        align-self: flex-start;
        background: #ffffff;
        color: #1e293b;
        border: 1px solid #e2e8f0;
        border-bottom-left-radius: 4px;
        box-shadow: 0 2px 6px rgba(0, 0, 0, 0.04);
      }
      .ai-msg-user {
        align-self: flex-end;
        background: var(--ai-primary);
        color: #ffffff;
        border-bottom-right-radius: 4px;
      }
      .ai-msg-sources {
        margin-top: 8px;
        padding-top: 6px;
        border-top: 1px dashed #cbd5e1;
        font-size: 11px;
        color: #64748b;
      }
      .ai-msg-feedback {
        margin-top: 8px;
        padding-top: 6px;
        border-top: 1px solid #f1f5f9;
        display: flex;
        align-items: center;
        justify-content: flex-end;
        gap: 6px;
      }
      .ai-fb-label {
        font-size: 10.5px;
        color: #94a3b8;
        margin-right: auto;
      }
      .ai-fb-btn {
        background: transparent;
        border: 1px solid #e2e8f0;
        color: #64748b;
        cursor: pointer;
        border-radius: 6px;
        padding: 3px 6px;
        display: inline-flex;
        align-items: center;
        gap: 3px;
        font-size: 11px;
        transition: all 0.15s ease;
      }
      .ai-fb-btn:hover {
        border-color: #cbd5e1;
        color: #0f172a;
        background: #f8fafc;
      }
      .ai-fb-btn.active-up {
        border-color: #a7f3d0;
        background: #ecfdf5;
        color: #047857;
      }
      .ai-fb-btn.active-down {
        border-color: #fecdd3;
        background: #fff1f2;
        color: #be123c;
      }
      .ai-fb-btn svg {
        width: 13px;
        height: 13px;
        stroke: currentColor;
        fill: none;
        stroke-width: 2;
        stroke-linecap: round;
        stroke-linejoin: round;
      }

      .ai-typing {
        display: none;
        align-self: flex-start;
        background: #ffffff;
        padding: 10px 14px;
        border-radius: 14px;
        border: 1px solid #e2e8f0;
        gap: 8px;
        align-items: center;
      }
      .ai-typing-dots {
        display: flex;
        gap: 4px;
        align-items: center;
      }
      .ai-typing-dots span {
        width: 6px;
        height: 6px;
        background: #94a3b8;
        border-radius: 50%;
        animation: ai-blink 1.2s infinite ease-in-out both;
      }
      .ai-typing-dots span:nth-child(1) { animation-delay: -0.32s; }
      .ai-typing-dots span:nth-child(2) { animation-delay: -0.16s; }
      .ai-typing-text {
        font-size: 12px;
        color: #475569;
        font-weight: 500;
        display: none;
      }
      .ai-typing-text.visible {
        display: inline;
      }
      @keyframes ai-blink {
        0%, 80%, 100% { transform: scale(0); }
        40% { transform: scale(1); }
      }

      .ai-starter-prompts {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
        margin-top: 10px;
      }
      .ai-starter-chip {
        background: #f1f5f9;
        color: #334155;
        border: 1px solid #cbd5e1;
        border-radius: 12px;
        padding: 5px 11px;
        font-size: 11.5px;
        font-weight: 500;
        cursor: pointer;
        transition: all 0.2s;
        text-align: left;
      }
      .ai-starter-chip:hover {
        background: var(--ai-primary);
        color: #ffffff;
        border-color: var(--ai-primary);
      }

      .ai-widget-footer {
        padding: 12px 16px;
        background: #ffffff;
        border-top: 1px solid #e2e8f0;
        display: flex;
        gap: 8px;
        align-items: center;
      }
      .ai-widget-input {
        flex: 1;
        border: 1px solid #cbd5e1;
        padding: 10px 14px;
        border-radius: 20px;
        font-size: 13.5px;
        outline: none;
        transition: border-color 0.2s;
      }
      .ai-widget-input:focus {
        border-color: var(--ai-primary);
      }
      .ai-widget-send {
        width: 38px;
        height: 38px;
        border-radius: 50%;
        background: var(--ai-primary);
        color: #ffffff;
        border: none;
        cursor: pointer;
        display: flex;
        align-items: center;
        justify-content: center;
        transition: background 0.2s;
        outline: none;
      }
      .ai-widget-send:hover {
        background: var(--ai-primary-hover);
      }
      .ai-widget-send svg {
        width: 18px;
        height: 18px;
        fill: #ffffff;
        margin-left: 2px;
      }

      @media (max-width: 480px) {
        .ai-widget-window {
          bottom: 0;
          right: 0;
          width: 100vw;
          height: 100vh;
          max-width: 100vw;
          max-height: 100vh;
          border-radius: 0;
        }
      }
    `;
    document.head.appendChild(styleEl);

    // 3. Inject Widget HTML
    const container = document.createElement("div");
    container.className = "ai-widget-container";
    container.innerHTML = `
      <button class="ai-widget-button" id="ai-widget-btn" title="Trò chuyện với Trợ lý AI">
        <svg viewBox="0 0 24 24">
          <path d="M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2zm0 14H6l-2 2V4h16v12z"/>
        </svg>
      </button>
      <div class="ai-widget-window" id="ai-widget-win">
        <div class="ai-widget-header">
          <div class="ai-widget-header-title">
            <div class="ai-widget-avatar" id="ai-widget-avatar">🤖</div>
            <div>
              <div class="ai-widget-name" id="ai-widget-name">Trợ Lý AI</div>
              <div class="ai-widget-status" id="ai-widget-status">Trực tuyến • Sẵn sàng hỗ trợ</div>
            </div>
          </div>
          <div class="ai-widget-header-actions">
            <button class="ai-widget-icon-btn" id="ai-widget-reset-btn" type="button" title="Bắt đầu cuộc trò chuyện mới" aria-label="Cuộc trò chuyện mới">
              <svg viewBox="0 0 24 24">
                <path d="M3 12a9 9 0 1 0 3-6.7L3 8" />
                <path d="M3 3v5h5" />
              </svg>
            </button>
            <button class="ai-widget-close" id="ai-widget-close-btn" type="button" title="Đóng khung chat" aria-label="Đóng">&times;</button>
          </div>
        </div>
        <div class="ai-widget-body" id="ai-widget-msgs">
          <div class="ai-msg ai-msg-bot" id="ai-widget-welcome-msg">
            <div id="ai-widget-initial-greeting">
              Xin chào Quý khách! 👋 Em là Trợ lý AI của dịch vụ. Quý khách cần hỗ trợ thông tin gì về quy trình, báo giá hoặc kỹ thuật của dịch vụ này ạ?
            </div>
            <div class="ai-starter-prompts" id="ai-widget-starter-chips"></div>
          </div>
          <div class="ai-typing" id="ai-widget-typing">
            <div class="ai-typing-dots"><span></span><span></span><span></span></div>
            <div class="ai-typing-text" id="ai-widget-typing-text"></div>
          </div>
        </div>
        <form class="ai-widget-footer" id="ai-widget-form">
          <input type="text" class="ai-widget-input" id="ai-widget-input" placeholder="Nhập câu hỏi của bạn..." autocomplete="off"/>
          <button type="submit" class="ai-widget-send" title="Gửi câu hỏi">
            <svg viewBox="0 0 24 24">
              <path d="M2.01 21L23 12 2.01 3 2 10l15 2-15 2z"/>
            </svg>
          </button>
        </form>
      </div>
    `;
    document.body.appendChild(container);

    // 4. Widget Logic & Handlers
    const btn = document.getElementById("ai-widget-btn");
    const win = document.getElementById("ai-widget-win");
    const closeBtn = document.getElementById("ai-widget-close-btn");
    const resetBtn = document.getElementById("ai-widget-reset-btn");
    const form = document.getElementById("ai-widget-form");
    const input = document.getElementById("ai-widget-input");
    const msgs = document.getElementById("ai-widget-msgs");
    const typing = document.getElementById("ai-widget-typing");
    const typingText = document.getElementById("ai-widget-typing-text");
    const welcomeMsg = document.getElementById("ai-widget-welcome-msg");

    let isOpen = false;

    function showTyping(statusText) {
      typing.style.display = "flex";
      if (typingText) {
        if (statusText && statusText.trim()) {
          typingText.textContent = statusText.trim();
          typingText.classList.add("visible");
        } else {
          typingText.textContent = "";
          typingText.classList.remove("visible");
        }
      }
      msgs.scrollTop = msgs.scrollHeight;
    }

    function hideTyping() {
      typing.style.display = "none";
      if (typingText) {
        typingText.textContent = "";
        typingText.classList.remove("visible");
      }
    }

    // Persistent Visitor ID (stored per domain in localStorage) & Enterprise Identity Token (sessionStorage)
    const VISITOR_KEY = "ai_widget_visitor_id";
    const IDENTITY_KEY = `ai_widget_identity_token:${serviceCode}`;
    function generateVisitorId() {
      return "vis_" + Math.random().toString(36).substring(2, 10) + Date.now().toString(36);
    }
    let visitorId = "";
    try {
      visitorId = localStorage.getItem(VISITOR_KEY) || "";
      if (!visitorId) {
        visitorId = generateVisitorId();
        localStorage.setItem(VISITOR_KEY, visitorId);
      }
    } catch (e) {
      visitorId = "vis_fallback_" + Date.now();
    }

    let identityToken = (currentScript && currentScript.getAttribute("data-identity-token")) || "";
    if (identityToken) {
      try {
        sessionStorage.setItem(IDENTITY_KEY, identityToken);
      } catch (_e) {
        // Ignore storage restrictions
      }
    } else {
      try {
        identityToken = sessionStorage.getItem(IDENTITY_KEY) || "";
      } catch (_e) {
        identityToken = "";
      }
    }

    function clearChatMessages() {
      Array.from(msgs.children).forEach((child) => {
        if (child !== welcomeMsg && child !== typing) {
          child.remove();
        }
      });
      hideTyping();
    }

    function toggleChat(openState) {
      isOpen = openState !== undefined ? openState : !isOpen;
      if (isOpen) {
        win.classList.add("open");
        input.focus();
      } else {
        win.classList.remove("open");
      }
    }

    btn.addEventListener("click", () => toggleChat());
    closeBtn.addEventListener("click", () => toggleChat(false));

    // Track session epoch & active SSE AbortController so identify()/logout()/reset cancel stale work
    let sessionEpoch = 0;
    let activeStreamAbort = null;

    function abortInFlightStream() {
      if (activeStreamAbort) {
        try { activeStreamAbort.abort(); } catch (_e) { /* ignore */ }
        activeStreamAbort = null;
      }
    }

    async function fetchWithIdentityRefresh(url, init) {
      const makeHeaders = () => {
        const h = Object.assign({}, (init && init.headers) || {});
        if (identityToken) h["X-Syragent-Identity"] = identityToken;
        else delete h["X-Syragent-Identity"];
        return h;
      };
      let res = await fetch(url, Object.assign({}, init || {}, { headers: makeHeaders() }));
      if (res.status === 401 && identityToken) {
        const errBody = await res.clone().json().catch(() => ({}));
        const code = errBody && errBody.detail && errBody.detail.code;
        if (code === "identity_expired" || code === "identity_invalid") {
          let refreshed = "";
          if (window.SyragentWidget && typeof window.SyragentWidget.onTokenExpired === "function") {
            try {
              const t = await window.SyragentWidget.onTokenExpired();
              refreshed = String((t && (t.identity_token || t.token)) || t || "").trim();
            } catch (_e) {
              refreshed = "";
            }
          }
          if (refreshed) {
            identityToken = refreshed;
            try { sessionStorage.setItem(IDENTITY_KEY, refreshed); } catch (_e) { /* ignore */ }
            res = await fetch(url, Object.assign({}, init || {}, { headers: makeHeaders() }));
          } else {
            // Clear stale/expired token so subsequent requests don't stay permanently stuck on 401
            identityToken = "";
            try { sessionStorage.removeItem(IDENTITY_KEY); } catch (_e) { /* ignore */ }
          }
        }
      }
      return res;
    }

    // Start a brand-new conversation session without deleting old transcript in Admin DB
    if (resetBtn) {
      resetBtn.addEventListener("click", () => {
        sessionEpoch += 1;
        abortInFlightStream();
        if (!identityToken) {
          visitorId = generateVisitorId();
          try {
            localStorage.setItem(VISITOR_KEY, visitorId);
          } catch (_e) {
            // Ignore storage restrictions
          }
        }
        clearChatMessages();
        input.value = "";
        input.focus();
      });
    }

    // Restore conversation history when returning (or after identify())
    async function loadChatHistory() {
      const reqEpoch = sessionEpoch;
      try {
        const res = await fetchWithIdentityRefresh(
          `${apiBase}/api/v1/chat/${encodedServiceCode}/history?visitor_id=${encodeURIComponent(visitorId)}`,
          { method: "GET" }
        );
        if (!res.ok || reqEpoch !== sessionEpoch) return;
        const data = await res.json();
        if (reqEpoch !== sessionEpoch) return;
        clearChatMessages();
        if (data && data.messages && data.messages.length > 0) {
          data.messages.forEach((msg) => {
            const sourcesList = (msg.sources || []).map((s) => (typeof s === "string" ? s : (s.source || ""))).filter(Boolean);
            appendMessage(msg.content, msg.role === "user", sourcesList, msg.id, msg.feedback || null);
          });
        }
      } catch (e) {
        // Silently skip if history unavailable
      }
    }

    // Public Enterprise JS SDK: window.SyragentWidget.identify() & logout()
    window.SyragentWidget = {
      identify: async function (opts) {
        sessionEpoch += 1;
        abortInFlightStream();
        const token = typeof opts === "string" ? opts : (opts && (opts.identity_token || opts.token)) || "";
        identityToken = String(token).trim();
        try {
          if (identityToken) {
            sessionStorage.setItem(IDENTITY_KEY, identityToken);
          } else {
            sessionStorage.removeItem(IDENTITY_KEY);
          }
        } catch (_e) {
          // Ignore storage restrictions
        }
        clearChatMessages();
        await loadChatHistory();
      },
      logout: function () {
        sessionEpoch += 1;
        abortInFlightStream();
        identityToken = "";
        try {
          sessionStorage.removeItem(IDENTITY_KEY);
        } catch (_e) {
          // Ignore storage restrictions
        }
        visitorId = generateVisitorId();
        try {
          localStorage.setItem(VISITOR_KEY, visitorId);
        } catch (_e) {
          // Ignore storage restrictions
        }
        clearChatMessages();
        input.value = "";
      },
      open: function () {
        toggleChat(true);
      },
      close: function () {
        toggleChat(false);
      },
    };

    // Dynamic customization loader from Server
    async function loadWidgetConfig() {
      try {
        const res = await fetch(`${apiBase}/api/v1/chat/${encodedServiceCode}/config`);
        if (!res.ok) return;
        const data = await res.json();
        const cfg = data.widget_config || {};

        // 1. Primary color
        if (cfg.primary_color) {
          container.style.setProperty("--ai-primary", cfg.primary_color);
          container.style.setProperty("--ai-primary-hover", cfg.primary_color);
        }

        // 2. Position (right vs left)
        if (cfg.position === "left") {
          container.classList.add("pos-left");
          win.classList.add("pos-left");
        }

        // 3. Agent Name
        if (cfg.agent_name) {
          const nameEl = document.getElementById("ai-widget-name");
          if (nameEl) nameEl.textContent = cfg.agent_name;
        }

        // 4. Subtitle / Status
        if (cfg.subtitle) {
          const subEl = document.getElementById("ai-widget-status");
          if (subEl) subEl.textContent = cfg.subtitle;
        }

        // 5. Avatar (safe DOM creation + http/https protocol check to prevent Stored XSS)
        const avatarEl = document.getElementById("ai-widget-avatar");
        if (avatarEl) {
          let renderedImg = false;
          if (cfg.avatar_type === "image" && typeof cfg.avatar_value === "string" && cfg.avatar_value.trim()) {
            try {
              const parsedAvatar = new URL(cfg.avatar_value.trim(), window.location.href);
              if (parsedAvatar.protocol === "http:" || parsedAvatar.protocol === "https:") {
                const img = document.createElement("img");
                img.src = parsedAvatar.href;
                img.alt = "Avatar";
                avatarEl.replaceChildren(img);
                renderedImg = true;
              }
            } catch (_e) {
              renderedImg = false;
            }
          }
          if (!renderedImg) {
            avatarEl.textContent = (cfg.avatar_type === "emoji" && cfg.avatar_value) ? String(cfg.avatar_value) : "🤖";
          }
        }

        // 6. Initial Greeting
        const greetingEl = document.getElementById("ai-widget-initial-greeting");
        if (greetingEl && cfg.greeting) {
          greetingEl.textContent = cfg.greeting;
        }

        // 7. Starter Prompts (Chips)
        const chipsContainer = document.getElementById("ai-widget-starter-chips");
        if (chipsContainer && cfg.starter_prompts && cfg.starter_prompts.length > 0) {
          chipsContainer.innerHTML = "";
          cfg.starter_prompts.forEach((promptText) => {
            if (!promptText || !promptText.trim()) return;
            const chip = document.createElement("button");
            chip.className = "ai-starter-chip";
            chip.type = "button";
            chip.textContent = promptText;
            chip.addEventListener("click", () => {
              input.value = promptText;
              form.dispatchEvent(new Event("submit"));
            });
            chipsContainer.appendChild(chip);
          });
        }
      } catch (e) {
        // Fallback silently to defaults
      }
    }
    loadWidgetConfig();
    loadChatHistory();

    function formatMarkdown(text) {
      return text
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/\n/g, "<br/>")
        .replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>");
    }

    function attachFeedbackBar(msgEl, messageId, initialFeedback = null) {
      if (!msgEl || !messageId) return;
      const existing = msgEl.querySelector(".ai-msg-feedback");
      if (existing) existing.remove();

      let currentFeedback = initialFeedback;
      const bar = document.createElement("div");
      bar.className = "ai-msg-feedback";

      const label = document.createElement("span");
      label.className = "ai-fb-label";

      const upBtn = document.createElement("button");
      upBtn.type = "button";
      upBtn.className = "ai-fb-btn";
      upBtn.title = "Câu trả lời hữu ích";
      upBtn.setAttribute("aria-label", "Hữu ích");
      upBtn.innerHTML = `<svg viewBox="0 0 24 24"><path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/></svg>`;

      const downBtn = document.createElement("button");
      downBtn.type = "button";
      downBtn.className = "ai-fb-btn";
      downBtn.title = "Câu trả lời chưa chính xác";
      downBtn.setAttribute("aria-label", "Chưa hữu ích");
      downBtn.innerHTML = `<svg viewBox="0 0 24 24"><path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/></svg>`;

      function syncButtons() {
        upBtn.classList.toggle("active-up", currentFeedback === "up");
        downBtn.classList.toggle("active-down", currentFeedback === "down");
        if (currentFeedback === "up") {
          label.textContent = "Cảm ơn đánh giá của bạn";
        } else if (currentFeedback === "down") {
          label.textContent = "Đã ghi nhận góp ý";
        } else {
          label.textContent = "Hữu ích?";
        }
      }

      async function sendFeedback(targetVal) {
        const nextVal = currentFeedback === targetVal ? null : targetVal;
        const prevVal = currentFeedback;
        currentFeedback = nextVal;
        syncButtons();
        try {
          const res = await fetchWithIdentityRefresh(
            `${apiBase}/api/v1/chat/${encodedServiceCode}/messages/${encodeURIComponent(messageId)}/feedback`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ visitor_id: visitorId, feedback: nextVal }),
            }
          );
          if (!res.ok) {
            currentFeedback = prevVal;
            syncButtons();
          }
        } catch (_err) {
          currentFeedback = prevVal;
          syncButtons();
        }
      }

      upBtn.addEventListener("click", () => sendFeedback("up"));
      downBtn.addEventListener("click", () => sendFeedback("down"));

      syncButtons();
      bar.appendChild(label);
      bar.appendChild(upBtn);
      bar.appendChild(downBtn);
      msgEl.appendChild(bar);
    }

    function appendMessage(text, isUser, sources = [], messageId = null, feedback = null) {
      const msgEl = document.createElement("div");
      msgEl.className = `ai-msg ${isUser ? "ai-msg-user" : "ai-msg-bot"}`;
      msgEl.innerHTML = formatMarkdown(text);

      if (!isUser && sources && sources.length > 0) {
        const srcEl = document.createElement("div");
        srcEl.className = "ai-msg-sources";
        srcEl.textContent = `📚 Nguồn tham khảo: ${sources.join(", ")}`;
        msgEl.appendChild(srcEl);
      }

      if (!isUser && messageId) {
        attachFeedbackBar(msgEl, messageId, feedback);
      }

      msgs.insertBefore(msgEl, typing);
      msgs.scrollTop = msgs.scrollHeight;
      return msgEl;
    }

    let isSending = false;
    const submitBtn = form.querySelector("button[type='submit']");

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const question = input.value.trim();
      if (!question || isSending) return;

      isSending = true;
      if (submitBtn) submitBtn.disabled = true;

      appendMessage(question, true);
      input.value = "";

      // Show typing indicator
      showTyping("");

      // Create Bot message placeholder
      let botMsgEl = null;
      let botText = "";
      let sourcesList = [];
      let hasReceivedFirstToken = false;
      let completedMessageId = null;

      function renderBotContent() {
        if (!botMsgEl) {
          botMsgEl = document.createElement("div");
          botMsgEl.className = "ai-msg ai-msg-bot";
          msgs.insertBefore(botMsgEl, typing);
        }
        let html = formatMarkdown(botText);
        if (sourcesList && sourcesList.length > 0) {
          const safeSources = sourcesList.map(s => s.replace(/&/g, "&amp;").replace(/</g, "&lt;")).join(", ");
          html += `<div class="ai-msg-sources">📚 Nguồn tham khảo: ${safeSources}</div>`;
        }
        botMsgEl.innerHTML = html;
        if (completedMessageId) {
          attachFeedbackBar(botMsgEl, completedMessageId, null);
        }
        msgs.scrollTop = msgs.scrollHeight;
      }

      const sendEpoch = sessionEpoch;
      const streamAbort = new AbortController();
      activeStreamAbort = streamAbort;

      try {
        const reqHeaders = {
          "Content-Type": "application/json",
        };
        // Only attach Syragent dashboard JWT for the platform's own support widget (never leak to 3rd-party services)
        if (serviceCode === "syragent-agent") {
          try {
            const jwtToken = localStorage.getItem("ai_agent_jwt_token");
            if (jwtToken) {
              reqHeaders["Authorization"] = `Bearer ${jwtToken}`;
            }
          } catch (_e) {
            // Ignore localStorage access errors in restricted iframes
          }
        }

        const res = await fetchWithIdentityRefresh(
          `${apiBase}/api/v1/chat/${encodedServiceCode}/stream`,
          {
            method: "POST",
            headers: reqHeaders,
            body: JSON.stringify({ question: question, visitor_id: visitorId }),
            signal: streamAbort.signal,
          }
        );

        if (sendEpoch !== sessionEpoch) return;

        if (!res.ok) {
          hideTyping();
          const errorData = await res.json().catch(() => ({}));
          let errDetail = errorData.detail || "Không thể kết nối đến máy chủ.";
          if (errDetail && typeof errDetail === "object") {
            if (errDetail.code === "identity_expired" || errDetail.code === "identity_invalid") {
              errDetail = "Phiên đăng nhập đã hết hạn. Vui lòng tải lại trang để tiếp tục.";
            } else {
              errDetail = errDetail.message || "Yêu cầu bị từ chối.";
            }
          }
          appendMessage(`⚠️ Lỗi: ${errDetail}`, false);
          return;
        }

        // Check for streaming body support
        if (!res.body || !res.body.getReader) {
          hideTyping();
          const text = await res.text();
          appendMessage(text, false);
          return;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";

        const processLine = (line) => {
          const trimmed = line.trim();
          if (!trimmed || !trimmed.startsWith("data: ")) return;
          const jsonStr = trimmed.slice(6).trim();
          if (!jsonStr) return;

          try {
            const event = JSON.parse(jsonStr);
            if (event.type === "sources") {
              sourcesList = event.sources || [];
            } else if (event.type === "status") {
              showTyping(event.message || "Đang phân tích & tra cứu công cụ...");
            } else if (event.type === "token") {
              if (!hasReceivedFirstToken) {
                hasReceivedFirstToken = true;
                hideTyping();
              }
              botText += event.token;
              renderBotContent();
            } else if (event.type === "done") {
              hideTyping();
              if (event.message_id) {
                completedMessageId = event.message_id;
              }
              if (botText.trim()) {
                renderBotContent();
              }
            } else if (event.type === "error") {
              hideTyping();
              botText += `\n⚠️ [Lỗi]: ${event.error || "Không nhận được phản hồi từ AI."}`;
              renderBotContent();
            }
          } catch (err) {
            console.error("SSE parse error:", err);
          }
        };

        while (true) {
          const { value, done } = await reader.read();
          if (sendEpoch !== sessionEpoch) return;
          if (done) {
            buffer += decoder.decode();
            if (buffer.trim()) {
              buffer.split("\n").forEach(processLine);
            }
            break;
          }

          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop(); // Keep uncompleted line in buffer
          lines.forEach(processLine);
        }

        hideTyping();
        if (!botText && !hasReceivedFirstToken && sendEpoch === sessionEpoch) {
          appendMessage("Xin lỗi, hiện tại không nhận được phản hồi từ AI.", false);
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          hideTyping();
          return;
        }
        hideTyping();
        if (botMsgEl && !botText) {
          botMsgEl.remove();
        }
        console.error("AI Widget Connection Error:", err);
        appendMessage(`⚠️ Có sự cố kết nối tới máy chủ AI Agent (${apiBase}). Vui lòng kiểm tra lại kết nối mạng hoặc đảm bảo backend đang chạy!`, false);
      } finally {
        if (activeStreamAbort === streamAbort) {
          activeStreamAbort = null;
        }
        isSending = false;
        if (submitBtn) submitBtn.disabled = false;
        input.focus();
      }
    });
  }

  // Safe DOM ready check
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initWidget);
  } else {
    initWidget();
  }
})();
