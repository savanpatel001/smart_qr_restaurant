(function () {
  "use strict";

  const csrfToken = () =>
    document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  let lastUnreadCount = Number(document.getElementById("mgrHeaderUnreadBadge")?.textContent || 0);
  let soundEnabled = true;

  function playAlertTone() {
    if (!soundEnabled) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(740, ctx.currentTime);
      gain.gain.setValueAtTime(0.06, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.26);
    } catch (_) {
      // Audio playback may be blocked prior to user interaction
    }
  }

  function renderBellNotifications(items) {
    const container = document.getElementById("mgrBellDropdownList");
    if (!container) return;
    if (!items || !items.length) {
      container.innerHTML = '<div class="py-3 text-muted small">No notifications yet.</div>';
      return;
    }
    container.innerHTML = "";
    items.slice(0, 8).forEach((item) => {
      const row = document.createElement("div");
      row.className = "p-2 border-bottom text-start " + (item.is_read ? "bg-white" : "bg-light fw-semibold");
      const top = document.createElement("div");
      top.className = "d-flex justify-content-between align-items-center gap-1";
      const title = document.createElement("span");
      title.className = "small text-truncate";
      title.textContent = item.title;
      const badge = document.createElement("span");
      badge.className = "badge bg-secondary-subtle text-dark";
      badge.style.fontSize = "0.65rem";
      badge.textContent = item.priority;
      top.append(title, badge);

      const meta = document.createElement("div");
      meta.className = "text-muted mt-1";
      meta.style.fontSize = "0.7rem";
      meta.textContent = `${item.uid} · ${item.created_at}`;

      row.append(top, meta);
      row.addEventListener("click", async () => {
        await fetch(`/manager/api/notifications/${item.id}/read`, {
          method: "POST",
          headers: { "X-CSRFToken": csrfToken() },
        });
        window.location.href = "/manager/notifications";
      });
      container.appendChild(row);
    });
  }

  async function pollManagerNotifications() {
    try {
      const res = await fetch("/manager/api/notifications", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      soundEnabled = Boolean(data.sound_enabled);
      const count = Number(data.unread_count || 0);
      [document.getElementById("mgrHeaderUnreadBadge"), document.getElementById("mgrSidebarUnreadBadge")].forEach(
        (el) => {
          if (!el) return;
          el.textContent = String(count);
          el.classList.toggle("d-none", count === 0);
        }
      );
      if (count > lastUnreadCount) {
        playAlertTone();
      }
      lastUnreadCount = count;
      renderBellNotifications(data.notifications || []);
    } catch (_) {
      // Keep quiet on transient network failures
    }
  }

  const soundBtn = document.getElementById("mgrSoundToggleBtn");
  soundBtn?.addEventListener("click", async () => {
    try {
      const res = await fetch("/manager/api/notifications/sound", {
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

  const searchInput = document.getElementById("mgrGlobalSearch");
  const searchDrop = document.getElementById("mgrGlobalSearchResults");
  let searchTimer = null;

  searchInput?.addEventListener("input", () => {
    clearTimeout(searchTimer);
    const q = searchInput.value.trim();
    if (q.length < 2) {
      searchDrop?.classList.add("d-none");
      return;
    }
    searchTimer = setTimeout(async () => {
      try {
        const res = await fetch(`/manager/api/search?q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        const data = await res.json();
        const rows = data.results || [];
        if (!searchDrop) return;
        searchDrop.innerHTML = "";
        if (!rows.length) {
          const empty = document.createElement("div");
          empty.className = "p-3 small text-muted";
          empty.textContent = "No matching records found.";
          searchDrop.appendChild(empty);
        } else {
          rows.forEach((r) => {
            const a = document.createElement("a");
            a.href = r.url;
            a.className = "d-flex justify-content-between align-items-center p-2 px-3 border-bottom text-decoration-none text-dark small";
            const txt = document.createElement("span");
            txt.textContent = r.label;
            const tp = document.createElement("span");
            tp.className = "badge bg-light text-dark border text-uppercase";
            tp.style.fontSize = "0.65rem";
            tp.textContent = r.type;
            a.append(txt, tp);
            searchDrop.appendChild(a);
          });
        }
        searchDrop.classList.remove("d-none");
      } catch (_) {}
    }, 220);
  });

  document.addEventListener("click", (e) => {
    if (searchDrop && !searchDrop.contains(e.target) && e.target !== searchInput) {
      searchDrop.classList.add("d-none");
    }
  });

  async function refreshManagerDailyDashboard() {
    const root = document.getElementById("mgrDashboardRoot");
    if (!root) return;
    try {
      const res = await fetch("/manager/api/daily-stats", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      const s = data.daily_stats || {};
      root.dataset.businessDate = s.business_date || "";

      const setTxt = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined && val !== null) el.textContent = String(val);
      };
      setTxt("mgrBusinessDateBadge", `Business Date: ${s.business_date} (${s.timezone || "Asia/Kolkata"})`);
      setTxt("kpiTodayRevenue", s.today_revenue);
      setTxt("kpiPaymentsTodayAmount", s.payments_today_amount);
      setTxt("kpiTodayOrders", s.today_orders);
      setTxt("kpiCompletedToday", s.completed_today);
      setTxt("kpiCancelledToday", s.cancelled_today);
      setTxt("kpiPendingToday", s.pending_today);
      setTxt("kpiCarryoverPending", s.carryover_pending);
      setTxt("kpiPaymentsToday", s.payments_today);
      setTxt("kpiOccupiedTables", `${data.occupied_count ?? 0}/${data.total_tables ?? 0}`);
      setTxt("kpiRequestsToday", s.customer_requests_today);
      setTxt("kpiWaiterCallsToday", s.waiter_calls_today);
      setTxt("kpiComplaintsToday", s.complaints_today);

      const k = data.kitchen_status || {};
      const w = data.waiter_status || {};
      setTxt("kpiKitchenPendingToday", k.pending ?? s.kitchen_pending_today);
      setTxt("kpiKitchenPreparingToday", k.preparing ?? s.kitchen_preparing_today);
      setTxt("kpiKitchenReadyToday", k.ready ?? s.kitchen_ready_today);
      setTxt("kpiWaiterOpenCalls", w.open_calls ?? s.open_waiter_calls_now);
      setTxt("kpiWaiterOpenBills", w.open_bills ?? s.open_bill_requests_now);
      setTxt("kpiWaiterOccupiedTables", `${data.occupied_count ?? 0}/${data.total_tables ?? 0}`);

      const chartEl = document.getElementById("mgrHourlySalesChart");
      if (chartEl && Array.isArray(data.hourly_sales)) {
        chartEl.innerHTML = "";
        data.hourly_sales.forEach((slot) => {
          const col = document.createElement("div");
          col.className = "chart-bar-col";
          col.title = `${slot.label}: ${slot.orders} orders (${slot.revenue_display})`;
          const topLbl = document.createElement("div");
          topLbl.className = "font-mono-num text-muted mb-1";
          topLbl.style.fontSize = "0.68rem";
          topLbl.textContent = String(slot.orders);
          const bar = document.createElement("div");
          bar.className = "df-chart-bar";
          bar.style.height = `${slot.height_pct}%`;
          const botLbl = document.createElement("div");
          botLbl.className = "font-mono-num text-muted mt-1";
          botLbl.style.fontSize = "0.7rem";
          botLbl.textContent = slot.label;
          col.append(topLbl, bar, botLbl);
          chartEl.appendChild(col);
        });
      }

      const tbody = document.getElementById("mgrDashboardOrdersBody");
      if (tbody && Array.isArray(data.recent_orders)) {
        tbody.innerHTML = "";
        if (!data.recent_orders.length) {
          tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">No orders recorded today yet.</td></tr>';
        } else {
          data.recent_orders.forEach((o) => {
            const tr = document.createElement("tr");
            const tdCode = document.createElement("td");
            tdCode.className = "fw-bold font-mono-num";
            tdCode.textContent = o.order_code;

            const tdTbl = document.createElement("td");
            const tblBadge = document.createElement("span");
            tblBadge.className = "badge bg-light text-dark border";
            tblBadge.textContent = o.table_number;
            tdTbl.appendChild(tblBadge);

            const tdGuest = document.createElement("td");
            tdGuest.textContent = o.customer_name;

            const tdStatus = document.createElement("td");
            const stBadge = document.createElement("span");
            stBadge.className = "badge bg-secondary-subtle text-dark";
            stBadge.textContent = o.status_label || o.status;
            tdStatus.appendChild(stBadge);

            const tdPay = document.createElement("td");
            tdPay.textContent = o.payment_status;

            const tdTotal = document.createElement("td");
            tdTotal.className = "text-end fw-semibold font-mono-num";
            tdTotal.textContent = o.total_display;

            const tdAction = document.createElement("td");
            tdAction.className = "text-end";
            const link = document.createElement("a");
            link.href = o.timeline_url;
            link.className = "btn btn-xs btn-outline-dark py-0 px-2";
            link.style.fontSize = "0.72rem";
            link.textContent = "Timeline";
            tdAction.appendChild(link);

            tr.append(tdCode, tdTbl, tdGuest, tdStatus, tdPay, tdTotal, tdAction);
            tbody.appendChild(tr);
          });
        }
      }

      const reqBox = document.getElementById("mgrDashboardRequestsBody");
      if (reqBox && Array.isArray(data.recent_requests)) {
        reqBox.innerHTML = "";
        if (!data.recent_requests.length) {
          reqBox.innerHTML = '<p class="text-muted small mb-0">No active customer requests or complaints today.</p>';
        } else {
          data.recent_requests.forEach((req) => {
            const card = document.createElement("div");
            card.className = "border rounded-1 p-2 px-3 mb-2 d-flex justify-content-between align-items-center gap-2";
            const left = document.createElement("div");
            left.className = "min-w-0";
            const title = document.createElement("div");
            title.className = "small fw-bold text-truncate";
            title.textContent = `${req.request_code} · ${req.subject}`;
            const meta = document.createElement("div");
            meta.className = "text-muted";
            meta.style.fontSize = "0.75rem";
            meta.textContent = `${req.customer_name} · ${req.priority} · ${req.status}`;
            left.append(title, meta);
            const btn = document.createElement("a");
            btn.href = req.action_url;
            btn.className = "btn btn-sm btn-outline-secondary flex-shrink-0";
            btn.textContent = "Manage";
            card.append(left, btn);
            reqBox.appendChild(card);
          });
        }
      }

      const notifBox = document.getElementById("mgrDashboardNotificationsBody");
      if (notifBox && Array.isArray(data.recent_notifications)) {
        notifBox.innerHTML = "";
        if (!data.recent_notifications.length) {
          notifBox.innerHTML = '<p class="text-muted small mb-0">No notifications recorded today yet.</p>';
        } else {
          data.recent_notifications.forEach((n) => {
            const row = document.createElement("div");
            const bdr = n.priority === "critical" ? "border-danger" : (n.priority === "high" ? "border-warning" : "border-success");
            row.className = `border-start border-3 ps-3 py-1 mb-3 df-slide-in ${bdr}`;
            const top = document.createElement("div");
            top.className = "d-flex justify-content-between align-items-center gap-2";
            const strong = document.createElement("strong");
            strong.className = "small";
            strong.textContent = n.title;
            const badge = document.createElement("span");
            badge.className = "badge bg-light text-dark border font-mono-num";
            badge.style.fontSize = "0.68rem";
            badge.textContent = n.event_type;
            top.append(strong, badge);
            row.appendChild(top);
            if (n.message) {
              const msg = document.createElement("div");
              msg.className = "text-muted small";
              msg.textContent = n.message;
              row.appendChild(msg);
            }
            const ts = document.createElement("div");
            ts.className = "text-muted";
            ts.style.fontSize = "0.72rem";
            ts.textContent = `${n.uid} · ${n.created_at}`;
            row.appendChild(ts);
            notifBox.appendChild(row);
          });
        }
      }
    } catch (_) {}
  }

  async function refreshManagerPaymentsDashboard() {
    const root = document.getElementById("mgrPaymentsRoot");
    if (!root) return;
    try {
      const params = new URLSearchParams();
      if (root.dataset.statusFilter) params.set("status", root.dataset.statusFilter);
      if (root.dataset.methodFilter) params.set("method", root.dataset.methodFilter);
      if (root.dataset.qFilter) params.set("q", root.dataset.qFilter);
      if (root.dataset.periodFilter) params.set("period", root.dataset.periodFilter);
      if (root.dataset.dateFilter) params.set("date", root.dataset.dateFilter);
      const res = await fetch(`/manager/api/payments?${params.toString()}`, { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      const data = await res.json();
      const m = data.upi_metrics || {};
      const setTxt = (id, val) => {
        const el = document.getElementById(id);
        if (el && val !== undefined && val !== null) el.textContent = String(val);
      };
      setTxt("payKpiTodayCount", m.today_paid_count);
      setTxt("payKpiTodayAmount", m.today_paid_amount);
      setTxt("payKpiTotalCount", m.total_count);
      setTxt("payKpiTotalAmount", m.total_amount);
      setTxt("payKpiPaidCount", m.paid_count);
      setTxt("payKpiPaidAmount", m.paid_amount);
      setTxt("payKpiPendingCount", m.pending_count);
      setTxt("payKpiFailedCount", m.failed_count);

      const byOrder = new Map((data.payments || []).map((p) => [p.order_code, p]));
      document.querySelectorAll("#mgrPaymentsTableBody tr[data-order-code]").forEach((tr) => {
        const p = byOrder.get(tr.dataset.orderCode);
        if (!p) return;
        const stCell = tr.querySelector(".pay-status-cell");
        if (stCell) {
          let cls = "bg-warning-subtle text-dark";
          if (p.status === "Paid") cls = "bg-success-subtle text-success";
          else if (["Failed", "Cancelled", "Expired"].includes(p.status)) cls = "bg-danger-subtle text-danger";
          stCell.innerHTML = "";
          const badge = document.createElement("span");
          badge.className = `badge ${cls}`;
          badge.textContent = p.status;
          stCell.appendChild(badge);
          if (p.failure_reason) {
            const err = document.createElement("div");
            err.className = "text-danger";
            err.style.fontSize = "0.7rem";
            err.textContent = p.failure_reason;
            stCell.appendChild(err);
          }
        }
        const refCell = tr.querySelector(".pay-ref-cell");
        if (refCell) {
          refCell.innerHTML = "";
          const d1 = document.createElement("div");
          d1.textContent = p.txn_ref || "-";
          refCell.appendChild(d1);
          if (p.gateway_payment_id) {
            const d2 = document.createElement("div");
            d2.style.fontSize = "0.7rem";
            d2.textContent = p.gateway_payment_id;
            refCell.appendChild(d2);
          }
        }
        const tCell = tr.querySelector(".pay-time-cell");
        if (tCell && p.timestamp_ist) tCell.textContent = p.timestamp_ist;
      });
    } catch (_) {}
  }

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest(".pay-details-btn");
    if (!btn) return;
    const code = btn.dataset.orderCode;
    const modalEl = document.getElementById("paymentDetailsModal");
    if (!code || !modalEl) return;
    document.getElementById("pdOrderCode").textContent = code;
    const body = document.getElementById("pdModalBody");
    body.textContent = "Loading...";
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
    try {
      const res = await fetch(`/manager/api/payments/${encodeURIComponent(code)}/details`, {
        headers: { Accept: "application/json" },
      });
      if (!res.ok) throw new Error("Failed to load payment details.");
      const d = await res.json();
      body.innerHTML = "";
      const summary = document.createElement("div");
      summary.className = "row g-2 mb-3 pb-3 border-bottom";
      const rows = [
        ["Order / Table", `${d.order_code} (${d.table_number})`],
        ["Guest", d.customer_name],
        ["Bill / Paid / Balance", `${d.amount_display} · Paid: ${d.paid_display || d.amount_display} · Bal: ${d.remaining_display || '0.00'}`],
        ["Method / App", `${d.payment_method}${d.upi_app ? " · " + d.upi_app.toUpperCase() : ""}`],
        ["Status", d.status],
        ["Transaction Ref", d.txn_ref],
        ["Gateway Provider / ID", `${d.gateway_provider || "-"} ${d.gateway_payment_id || ""}`],
        ["Created (IST)", d.created_at_ist],
        ["Verified (IST)", d.verified_at_ist],
        ["Expires (IST)", d.expires_at_ist],
        ["Refund Status", `${d.refund_status} (${d.refund_amount})`],
      ];
      rows.forEach(([k, v]) => {
        const col = document.createElement("div");
        col.className = "col-sm-6";
        const lbl = document.createElement("div");
        lbl.className = "text-muted";
        lbl.textContent = k;
        const val = document.createElement("div");
        val.className = "fw-semibold font-mono-num";
        val.textContent = v || "—";
        col.append(lbl, val);
        summary.appendChild(col);
      });
      body.appendChild(summary);

      const hTitle = document.createElement("h6");
      hTitle.className = "fw-bold mb-2";
      hTitle.textContent = "Payment Status History";
      body.appendChild(hTitle);

      const list = document.createElement("div");
      list.className = "list-group list-group-flush";
      (d.history || []).forEach((h) => {
        const item = document.createElement("div");
        item.className = "list-group-item px-0 py-2 d-flex justify-content-between align-items-start gap-2";
        const left = document.createElement("div");
        const badge = document.createElement("span");
        badge.className = "badge bg-light text-dark border me-1";
        badge.textContent = `${h.previous_status || "init"} → ${h.new_status}`;
        const src = document.createElement("span");
        src.className = "text-muted ms-1";
        src.textContent = `(${h.source})`;
        const note = document.createElement("div");
        note.className = "text-muted mt-1";
        note.style.fontSize = "0.75rem";
        note.textContent = h.note || "";
        left.append(badge, src, note);
        const right = document.createElement("div");
        right.className = "text-muted font-mono-num text-nowrap";
        right.style.fontSize = "0.72rem";
        right.textContent = h.created_at_ist;
        item.append(left, right);
        list.appendChild(item);
      });
      if (!(d.history || []).length) {
        const empty = document.createElement("div");
        empty.className = "text-muted";
        empty.textContent = "No transition events logged yet.";
        list.appendChild(empty);
      }
      body.appendChild(list);
    } catch (err) {
      body.textContent = err.message;
    }
  });

  function setLiveBadge(text, cls) {
    const el = document.getElementById("mgrLiveStatusBadge");
    if (!el) return;
    el.className = `badge ${cls}`;
    el.textContent = text;
  }

  document.addEventListener("DOMContentLoaded", () => {
    const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (!reducedMotion) {
      document.querySelectorAll(".df-count-up[data-count-target]").forEach((el) => {
        const target = parseInt(el.dataset.countTarget || "0", 10);
        if (!Number.isFinite(target) || target <= 0) return;
        const startTime = performance.now();
        const duration = 380;
        const step = (now) => {
          const prog = Math.min(1, (now - startTime) / duration);
          const eased = 1 - Math.pow(1 - prog, 3);
          el.textContent = String(Math.round(target * eased));
          if (prog < 1) requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      });
    }
    pollManagerNotifications();
    setInterval(pollManagerNotifications, 6000);
    setInterval(() => {
      const root = document.getElementById("mgrDashboardRoot");
      if (!root) return;
      // Auto-detect IST date rollover (e.g. midnight 00:00 Asia/Kolkata)
      try {
        const istDate = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
        if (root.dataset.businessDate && root.dataset.businessDate !== istDate) {
          refreshManagerDailyDashboard();
        }
      } catch (_) {}
    }, 15000);

    if (typeof window.io === "function") {
      const mgrSocket = window.io({ transports: ["websocket", "polling"], reconnection: true });
      mgrSocket.on("connect", () => {
        setLiveBadge("Live Sync: Connected", "bg-success text-white");
        mgrSocket.emit("join_manager_center");
        pollManagerNotifications();
        refreshManagerDailyDashboard();
        refreshManagerPaymentsDashboard();
      });
      mgrSocket.on("reconnecting", () => setLiveBadge("Live Sync: Reconnecting...", "bg-warning text-dark"));
      mgrSocket.on("disconnect", () => setLiveBadge("Live Sync: Offline", "bg-danger text-white"));
      ["new_waiter_request", "waiter_request_status_updated", "manager_notification", "manager_dashboard_update"].forEach((ev) => {
        mgrSocket.on(ev, () => {
          pollManagerNotifications();
          refreshManagerDailyDashboard();
          refreshManagerPaymentsDashboard();
        });
      });
    } else {
      setLiveBadge("Live Sync: Polling", "bg-secondary text-white");
      setInterval(() => {
        refreshManagerDailyDashboard();
        refreshManagerPaymentsDashboard();
      }, 8000);
    }
  });
})();
