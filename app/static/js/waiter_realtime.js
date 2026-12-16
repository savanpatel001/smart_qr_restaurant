(function () {
  "use strict";

  const root = document.getElementById("waiterDeskRoot");
  if (!root) return;

  const connEl = document.getElementById("waiterConnStatus");
  const callsList = document.getElementById("waiterCallsList");
  const callsCountEl = document.getElementById("waiterCallsCount");
  const billsList = document.getElementById("waiterBillsList");
  const billsCountEl = document.getElementById("waiterBillsCount");
  const soundBtn = document.getElementById("waiterSoundToggle");

  let soundEnabled = !(soundBtn && soundBtn.innerHTML.includes("bi-volume-mute"));
  let fallbackTimer = null;
  let socket = null;

  const csrfToken = () =>
    document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  function playChime() {
    if (!soundEnabled) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.setValueAtTime(880, ctx.currentTime);
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.28);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.29);
    } catch (_) {}
  }

  function setConnStatus(state) {
    if (!connEl) return;
    connEl.dataset.state = state;
    if (state === "connected") {
      connEl.className = "badge bg-success rounded-1 px-2 py-1";
      connEl.innerHTML = '<i class="bi bi-wifi me-1"></i>Connected';
    } else if (state === "offline") {
      connEl.className = "badge bg-danger rounded-1 px-2 py-1";
      connEl.innerHTML = '<i class="bi bi-wifi-off me-1"></i>Offline';
    } else {
      connEl.className = "badge bg-warning text-dark rounded-1 px-2 py-1";
      connEl.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>Reconnecting...';
    }
  }

  function refreshCounters() {
    if (callsList && callsCountEl) {
      const n = callsList.querySelectorAll("[data-waiter-call-id]").length;
      callsCountEl.textContent = String(n);
      let empty = document.getElementById("waiterCallsEmpty");
      if (n === 0 && !empty) {
        empty = document.createElement("p");
        empty.id = "waiterCallsEmpty";
        empty.className = "text-muted small mb-0";
        empty.textContent = "No open waiter calls.";
        callsList.appendChild(empty);
      } else if (n > 0 && empty) {
        empty.remove();
      }
    }
    if (billsList && billsCountEl) {
      const b = billsList.querySelectorAll("[data-bill-id]").length;
      billsCountEl.textContent = String(b);
      let empty = document.getElementById("waiterBillsEmpty");
      if (b === 0 && !empty) {
        empty = document.createElement("p");
        empty.id = "waiterBillsEmpty";
        empty.className = "text-muted small mb-0";
        empty.textContent = "No pending bill requests.";
        billsList.appendChild(empty);
      } else if (b > 0 && empty) {
        empty.remove();
      }
    }
  }

  function buildWaiterCallCard(call) {
    const isHigh = ["bill_request", "allergy_menu"].includes(call.reason || "");
    const card = document.createElement("div");
    card.className = `border rounded-1 p-3 mb-2 bg-white df-slide-in ${isHigh ? "border-warning" : ""}`;
    card.setAttribute("data-waiter-badge", "");
    card.setAttribute("data-waiter-call-id", String(call.id));
    card.setAttribute("data-status", call.status || "Open");

    const top = document.createElement("div");
    top.className = "d-flex flex-wrap justify-content-between align-items-center gap-2";

    const info = document.createElement("div");
    info.className = "small d-flex flex-wrap align-items-center gap-2";
    const tblEl = document.createElement("span");
    tblEl.className = "badge text-white font-mono-num px-2 py-1";
    tblEl.style.background = "var(--df-charcoal)";
    tblEl.textContent = call.table_number || "";
    const prioEl = document.createElement("span");
    prioEl.className = `badge rounded-1 ${isHigh ? "bg-danger-subtle text-danger" : "badge-olive"}`;
    prioEl.textContent = isHigh ? "High Priority" : "Normal";
    const reasonEl = document.createElement("span");
    reasonEl.className = "fw-semibold";
    reasonEl.textContent = call.reason_label || call.reason || "";
    info.append(tblEl, prioEl, reasonEl);
    if (call.note) {
      const noteEl = document.createElement("span");
      noteEl.className = "text-muted";
      noteEl.textContent = ` (${call.note})`;
      info.appendChild(noteEl);
    }
    if (call.time) {
      const timeEl = document.createElement("span");
      timeEl.className = "text-muted ms-1";
      timeEl.textContent = `(${call.time})`;
      info.appendChild(timeEl);
    }

    const stBadge = document.createElement("span");
    stBadge.className = "badge bg-dark-subtle text-dark font-mono-num";
    stBadge.setAttribute("data-call-status-badge", "");
    stBadge.textContent = call.status || "Open";

    top.append(info, stBadge);

    const btns = document.createElement("div");
    btns.className = "d-flex flex-wrap gap-1 mt-2";
    [
      { label: "Accept", status: "Accepted", cls: "btn btn-xs btn-outline-primary py-0 px-2" },
      { label: "In Progress", status: "In Progress", cls: "btn btn-xs btn-outline-info py-0 px-2" },
      { label: "Done", status: "Resolved", cls: "btn btn-xs btn-brand py-0 px-2" },
      { label: "Cancel", status: "Cancelled", cls: "btn btn-xs btn-outline-danger py-0 px-2" },
    ].forEach((b) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = b.cls;
      btn.style.fontSize = "0.72rem";
      btn.setAttribute("data-call-action", b.status);
      btn.setAttribute("data-call-id", String(call.id));
      btn.textContent = b.label;
      btns.appendChild(btn);
    });

    card.append(top, btns);
    return card;
  }

  function upsertWaiterCall(call, notifySound) {
    if (!callsList || !call || call.id === undefined) return;
    const active = ["Open", "Assigned", "Accepted", "In Progress"].includes(call.status);
    const existing = callsList.querySelector(`[data-waiter-call-id="${call.id}"]`);

    if (!active) {
      if (existing) existing.remove();
      refreshCounters();
      return;
    }

    if (existing) {
      existing.setAttribute("data-status", call.status);
      const badge = existing.querySelector("[data-call-status-badge]");
      if (badge) badge.textContent = call.status;
      return;
    }

    const card = buildWaiterCallCard(call);
    callsList.prepend(card);
    refreshCounters();
    if (notifySound) playChime();
  }

  function upsertBillRequest(bill, notifySound) {
    if (!billsList || !bill || bill.id === undefined) return;
    const existing = billsList.querySelector(`[data-bill-id="${bill.id}"]`);
    if (bill.status !== "Open") {
      if (existing) existing.remove();
      refreshCounters();
      return;
    }
    if (existing) return;

    const row = document.createElement("div");
    row.className = "border rounded-1 p-2 px-3 mb-2 d-flex justify-content-between align-items-center bg-white";
    row.setAttribute("data-bill-badge", "");
    row.setAttribute("data-bill-id", String(bill.id));

    const txt = document.createElement("div");
    txt.className = "small";
    const strong = document.createElement("strong");
    strong.textContent = bill.table_number || "";
    txt.appendChild(strong);
    txt.appendChild(
      document.createTextNode(
        `${bill.order_code ? ` (${bill.order_code})` : ""} · ${bill.payment_preference || ""}${bill.note ? ` (${bill.note})` : ""}`
      )
    );

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-sm btn-brand";
    btn.setAttribute("data-resolve-bill", String(bill.id));
    btn.textContent = "Mark Delivered";

    row.append(txt, btn);
    billsList.prepend(row);
    refreshCounters();
    if (notifySound) playChime();
  }

  async function syncWaiterFeed() {
    try {
      const res = await fetch("/waiter/api/feed", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      soundEnabled = Boolean(data.sound_enabled);

      const serverCalls = data.waiter_calls || [];
      const serverCallIds = new Set(serverCalls.map((c) => String(c.id)));
      callsList?.querySelectorAll("[data-waiter-call-id]").forEach((el) => {
        if (!serverCallIds.has(el.getAttribute("data-waiter-call-id"))) el.remove();
      });
      serverCalls.forEach((c) => upsertWaiterCall(c, false));

      const serverBills = data.bill_requests || [];
      const serverBillIds = new Set(serverBills.map((b) => String(b.id)));
      billsList?.querySelectorAll("[data-bill-id]").forEach((el) => {
        if (!serverBillIds.has(el.getAttribute("data-bill-id"))) el.remove();
      });
      serverBills.forEach((b) => upsertBillRequest(b, false));

      refreshCounters();
    } catch (_) {}
  }

  function startFallbackPolling() {
    if (fallbackTimer) return;
    fallbackTimer = setInterval(syncWaiterFeed, 3000);
  }

  function stopFallbackPolling() {
    if (!fallbackTimer) return;
    clearInterval(fallbackTimer);
    fallbackTimer = null;
  }

  // Handle inline status transition buttons
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-call-action]");
    if (!btn) return;
    const callId = btn.getAttribute("data-call-id");
    const status = btn.getAttribute("data-call-action");
    try {
      const res = await fetch(`/api/waiter-calls/${callId}/status`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken(),
          Accept: "application/json",
        },
        body: JSON.stringify({ status }),
      });
      if (!res.ok) return;
      const updated = await res.json();
      upsertWaiterCall(updated, false);
    } catch (_) {}
  });

  soundBtn?.addEventListener("click", async () => {
    try {
      const res = await fetch("/waiter/api/sound", {
        method: "POST",
        headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
      });
      if (!res.ok) return;
      const data = await res.json();
      soundEnabled = Boolean(data.sound_enabled);
      soundBtn.innerHTML = soundEnabled
        ? '<i class="bi bi-volume-up"></i>'
        : '<i class="bi bi-volume-mute"></i>';
    } catch (_) {}
  });

  window.addEventListener("offline", () => {
    setConnStatus("offline");
    startFallbackPolling();
  });

  window.addEventListener("online", () => {
    setConnStatus("reconnecting");
    syncWaiterFeed();
    if (socket && !socket.connected) socket.connect();
  });

  if (typeof window.io === "function") {
    socket = window.io({
      transports: ["websocket", "polling"],
      reconnection: true,
      reconnectionDelay: 800,
      reconnectionDelayMax: 3000,
    });

    socket.on("connect", () => {
      setConnStatus("connected");
      stopFallbackPolling();
      socket.emit("join_waiter_desk");
      syncWaiterFeed();
    });

    socket.on("disconnect", () => {
      setConnStatus(navigator.onLine ? "reconnecting" : "offline");
      startFallbackPolling();
    });

    socket.on("connect_error", () => {
      setConnStatus(navigator.onLine ? "reconnecting" : "offline");
      startFallbackPolling();
    });

    socket.io.on("reconnect_attempt", () => {
      setConnStatus("reconnecting");
    });

    socket.on("new_waiter_request", (payload) => {
      if (!payload) return;
      if (payload.kind === "bill_request") {
        upsertBillRequest(payload, true);
      } else if (payload.kind === "waiter_call") {
        upsertWaiterCall(payload, true);
      } else if (payload.kind === "customer_request") {
        syncWaiterFeed();
        playChime();
      }
    });

    socket.on("waiter_request_status_updated", (payload) => {
      if (!payload) return;
      if (payload.kind === "bill_request") {
        upsertBillRequest(payload, false);
      } else if (payload.kind === "waiter_call") {
        upsertWaiterCall(payload, false);
      } else if (payload.kind === "customer_request") {
        const badge = document.querySelector(`[data-cust-req-id="${payload.id}"] [data-cust-req-status]`);
        if (badge) badge.textContent = payload.status;
      }
    });
  } else {
    setConnStatus("offline");
    startFallbackPolling();
  }
})();
