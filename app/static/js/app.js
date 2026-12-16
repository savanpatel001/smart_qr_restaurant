/**
 * DineFlow QR — Multilingual & Backend-Connected Frontend Layer
 * Communicates with Flask REST APIs using CSRF protection and JSON i18n bundle.
 */

(function () {
  "use strict";

  const LANG_STORAGE_KEY = "dineflow_lang_v1";
  const I18N = window.DF_I18N || { lang: "en", js: {}, cart: {}, common: {}, status: {}, kitchen: {}, errors: {} };

  function tr(section, key, vars = {}) {
    const bucket = I18N[section] || {};
    let msg = bucket[key] || key;
    Object.entries(vars).forEach(([k, v]) => {
      msg = msg.replace(new RegExp(`\\{${k}\\}`, "g"), String(v));
    });
    return msg;
  }

  function getCsrfToken() {
    return document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
  }

  async function apiFetch(url, options = {}) {
    const headers = Object.assign(
      {
        "Content-Type": "application/json",
        "X-CSRFToken": getCsrfToken(),
      },
      options.headers || {}
    );
    const resp = await fetch(url, Object.assign({}, options, { headers }));
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || tr("errors", "request_failed"));
    }
    return data;
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatMoney(amount) {
    const symbol = I18N.currency || "$";
    return symbol + Number(amount || 0).toFixed(2);
  }

  function showToast(title, message, variant = "dark") {
    const container = document.getElementById("dfToastContainer");
    if (!container) return;

    const iconMap = {
      success: "bi-check-circle-fill text-success",
      warning: "bi-exclamation-triangle-fill text-warning",
      danger: "bi-x-circle-fill text-danger",
      dark: "bi-bell-fill text-warning",
    };

    const el = document.createElement("div");
    el.className = "toast align-items-center border shadow-sm rounded-1 overflow-hidden";
    el.setAttribute("role", "alert");
    el.innerHTML = `
      <div class="d-flex bg-white p-3 align-items-start gap-2">
        <i class="bi ${iconMap[variant] || iconMap.dark} fs-5 mt-1"></i>
        <div class="flex-grow-1">
          <div class="fw-bold small text-dark">${escapeHtml(title)}</div>
          <div class="text-muted small">${escapeHtml(message)}</div>
        </div>
        <button type="button" class="btn-close ms-2" data-bs-dismiss="toast" aria-label="Close"></button>
      </div>
    `;
    container.appendChild(el);
    const bsToast = new bootstrap.Toast(el, { delay: 3200 });
    bsToast.show();
    el.addEventListener("hidden.bs.toast", () => el.remove());
  }

  // ---------- Language Selection & Persistence (localStorage + Server) ----------
  async function switchLanguage(lang, reloadAfter = true) {
    if (!["en", "gu", "hi"].includes(lang)) return;
    localStorage.setItem(LANG_STORAGE_KEY, lang);
    try {
      await apiFetch("/api/language", {
        method: "POST",
        body: JSON.stringify({ lang }),
      });
    } catch (_) {
      // Fallback via GET /set-language if POST fails
    }
    if (reloadAfter) {
      const url = new URL(window.location.href);
      url.searchParams.delete("welcome");
      url.searchParams.delete("lang");
      window.location.href = url.toString();
    }
  }

  function initLanguageControls() {
    // Sync returning customer's saved localStorage language if no explicit ?lang= and no cookie yet
    const urlParams = new URLSearchParams(window.location.search);
    const hasCookie = document.cookie.split(";").some((c) => c.trim().startsWith("df_lang="));
    const saved = localStorage.getItem(LANG_STORAGE_KEY);
    if (!urlParams.get("lang") && !hasCookie && saved && ["en", "gu", "hi"].includes(saved) && saved !== I18N.lang) {
      switchLanguage(saved, true);
      return;
    }

    document.addEventListener("click", (e) => {
      const langLink = e.target.closest("[data-set-lang]");
      if (!langLink) return;
      e.preventDefault();
      switchLanguage(langLink.dataset.setLang, true);
    });

    const welcomeModalEl = document.getElementById("qrLanguageWelcomeModal");
    if (welcomeModalEl) {
      if (welcomeModalEl.parentElement !== document.body) {
        document.body.appendChild(welcomeModalEl);
      }
      if (typeof window.bootstrap !== "undefined") {
        window.bootstrap.Modal.getOrCreateInstance(welcomeModalEl).show();
      }
    }
  }

  function initModalStackingGuard() {
    document.addEventListener("show.bs.modal", (e) => {
      const modalEl = e.target;
      if (modalEl && modalEl.classList?.contains("modal") && modalEl.parentElement !== document.body) {
        document.body.appendChild(modalEl);
      }
    });
    document.addEventListener("hidden.bs.modal", () => {
      if (!document.querySelector(".modal.show")) {
        document.querySelectorAll(".modal-backdrop").forEach((el) => el.remove());
        document.body.classList.remove("modal-open");
        document.body.style.removeProperty("overflow");
        document.body.style.removeProperty("padding-right");
      }
    });
  }

  function applyCartSummaryToDom(summary) {
    document.querySelectorAll("[data-cart-count]").forEach((el) => {
      el.textContent = summary.total_qty ?? 0;
      el.classList.remove("df-cart-pop");
      void el.offsetWidth;
      el.classList.add("df-cart-pop");
    });
    document.querySelectorAll("[data-cart-subtotal]").forEach((el) => {
      el.textContent = formatMoney(summary.subtotal ?? 0);
    });
    const stickyBar = document.getElementById("stickyCartBar");
    if (stickyBar) {
      stickyBar.classList.toggle("d-none", (summary.total_qty ?? 0) === 0);
    }
  }

  // ---------- Quick Add From Menu / Home ----------
  function bindQuickAddButtons() {
    document.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-add-to-cart]");
      if (!btn) return;
      e.preventDefault();

      try {
        const summary = await apiFetch("/api/cart/add", {
          method: "POST",
          body: JSON.stringify({
            food_item_id: Number(btn.dataset.id),
            quantity: 1,
            addon_ids: [],
            note: "",
          }),
        });
        applyCartSummaryToDom(summary);
        showToast(
          tr("js", "added_title"),
          tr("js", "added_msg", { name: btn.dataset.name }),
          "success"
        );
      } catch (err) {
        showToast(tr("js", "could_not_add"), err.message, "danger");
      }
    });
  }

  // ---------- Menu Search & Category Filter ----------
  function initMenuFilters() {
    const grid = document.getElementById("menuItemsGrid");
    if (!grid) return;

    const searchInput = document.getElementById("menuSearchInput");
    const vegSwitch = document.getElementById("vegOnlySwitch");
    const catButtons = document.querySelectorAll("[data-category-filter]");
    const emptyState = document.getElementById("menuEmptyState");
    const visibleCountEl = document.getElementById("menuVisibleCount");
    let activeCategory = "all";

    function applyFilters() {
      const query = (searchInput ? searchInput.value : "").trim().toLowerCase();
      const vegOnly = vegSwitch ? vegSwitch.checked : false;
      let visibleCount = 0;

      grid.querySelectorAll("[data-menu-card]").forEach((card) => {
        const cat = card.dataset.category;
        const name = (card.dataset.name || "").toLowerCase();
        const desc = (card.dataset.desc || "").toLowerCase();
        const isVeg = card.dataset.veg === "true";

        const show =
          (activeCategory === "all" || cat === activeCategory) &&
          (!query || name.includes(query) || desc.includes(query)) &&
          (!vegOnly || isVeg);

        card.classList.toggle("d-none", !show);
        if (show) visibleCount++;
      });

      if (visibleCountEl) {
        visibleCountEl.textContent = tr("menu", "dishes_available", { count: visibleCount });
      }
      if (emptyState) {
        emptyState.classList.toggle("d-none", visibleCount > 0);
      }
    }

    catButtons.forEach((btn) => {
      btn.addEventListener("click", () => {
        catButtons.forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        activeCategory = btn.dataset.categoryFilter;
        applyFilters();
      });
    });

    if (searchInput) searchInput.addEventListener("input", applyFilters);
    if (vegSwitch) vegSwitch.addEventListener("change", applyFilters);
  }

  // ---------- Food Details Customization ----------
  function initFoodDetails() {
    const detailForm = document.getElementById("foodDetailForm");
    if (!detailForm) return;

    const basePrice = parseFloat(detailForm.dataset.basePrice || "0");
    const qtyInput = document.getElementById("detailQtyInput");
    const totalEl = document.getElementById("detailComputedPrice");

    function recalc() {
      const qty = Math.max(1, parseInt(qtyInput.value || "1", 10));
      let addonsSum = 0;
      detailForm.querySelectorAll(".addon-checkbox:checked").forEach((cb) => {
        addonsSum += parseFloat(cb.dataset.addonPrice || "0");
      });
      if (totalEl) totalEl.textContent = formatMoney((basePrice + addonsSum) * qty);
    }

    document.getElementById("detailQtyMinus")?.addEventListener("click", () => {
      qtyInput.value = Math.max(1, parseInt(qtyInput.value || "1", 10) - 1);
      recalc();
    });
    document.getElementById("detailQtyPlus")?.addEventListener("click", () => {
      qtyInput.value = Math.min(20, parseInt(qtyInput.value || "1", 10) + 1);
      recalc();
    });
    detailForm.querySelectorAll(".addon-checkbox").forEach((cb) => cb.addEventListener("change", recalc));

    detailForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const qty = Math.max(1, parseInt(qtyInput.value || "1", 10));
      const addonIds = [...detailForm.querySelectorAll(".addon-checkbox:checked")].map(
        (cb) => cb.dataset.addonId
      );
      const note = document.getElementById("detailSpecialNote")?.value.trim() || "";

      try {
        const summary = await apiFetch("/api/cart/add", {
          method: "POST",
          body: JSON.stringify({
            food_item_id: Number(detailForm.dataset.itemId),
            quantity: qty,
            addon_ids: addonIds,
            note,
          }),
        });
        applyCartSummaryToDom(summary);
        showToast(
          tr("js", "added_title"),
          tr("js", "added_msg", { name: detailForm.dataset.itemName }),
          "success"
        );
      } catch (err) {
        showToast(tr("js", "could_not_add"), err.message, "danger");
      }
    });

    recalc();
  }

  // ---------- Server-Backed Shopping Cart Page ----------
  function initCartPage() {
    const cartListEl = document.getElementById("cartItemsContainer");
    if (!cartListEl) return;

    const emptyEl = document.getElementById("cartEmptyState");
    const contentEl = document.getElementById("cartContentWrap");

    function renderSummary(summary) {
      applyCartSummaryToDom(summary);
      if (!summary.items || summary.items.length === 0) {
        emptyEl?.classList.remove("d-none");
        contentEl?.classList.add("d-none");
        return;
      }
      emptyEl?.classList.add("d-none");
      contentEl?.classList.remove("d-none");

      const eachLabel = escapeHtml(tr("common", "each"));
      const noteLabel = escapeHtml(tr("common", "note"));
      const removeLabel = escapeHtml(tr("cart", "remove"));

      cartListEl.innerHTML = summary.items
        .map((item) => {
          const addonsHtml =
            item.addons && item.addons.length
              ? `<div class="small text-muted mt-1"><i class="bi bi-plus-circle me-1"></i>${escapeHtml(
                item.addons.join(", ")
              )}</div>`
              : "";
          const noteHtml = item.note
            ? `<div class="small text-warning-emphasis mt-1"><i class="bi bi-chat-left-text me-1"></i>${noteLabel}: ${escapeHtml(
              item.note
            )}</div>`
            : "";

          return `
            <div class="d-flex gap-3 py-3 border-bottom align-items-center">
              <img src="/static/${escapeHtml(item.image)}" alt="${escapeHtml(item.name)}"
                   class="rounded-1 object-fit-cover flex-shrink-0" width="84" height="84">
              <div class="flex-grow-1 min-w-0">
                <div class="d-flex justify-content-between align-items-start gap-2">
                  <h6 class="fw-bold mb-0 text-truncate">${escapeHtml(item.name)}</h6>
                  <span class="fw-bold font-mono-num">${formatMoney(item.line_total)}</span>
                </div>
                <div class="small text-muted">${formatMoney(item.unit_combined)} ${eachLabel}</div>
                ${addonsHtml}
                ${noteHtml}
                <div class="d-flex align-items-center justify-content-between mt-2">
                  <div class="btn-group btn-group-sm" role="group">
                    <button type="button" class="btn btn-outline-secondary" data-cart-update="${escapeHtml(item.line_key)}" data-next-qty="${item.quantity - 1}">
                      <i class="bi bi-dash"></i>
                    </button>
                    <span class="btn btn-outline-secondary disabled text-dark fw-semibold px-3">${item.quantity}</span>
                    <button type="button" class="btn btn-outline-secondary" data-cart-update="${escapeHtml(item.line_key)}" data-next-qty="${item.quantity + 1}">
                      <i class="bi bi-plus"></i>
                    </button>
                  </div>
                  <button type="button" class="btn btn-sm btn-link text-danger text-decoration-none" data-cart-remove="${escapeHtml(item.line_key)}">
                    <i class="bi bi-trash3 me-1"></i>${removeLabel}
                  </button>
                </div>
              </div>
            </div>
          `;
        })
        .join("");

      document.getElementById("cartSubtotalVal").textContent = formatMoney(summary.subtotal);
      document.getElementById("cartTaxVal").textContent = formatMoney(summary.tax_amount);
      document.getElementById("cartServiceVal").textContent = formatMoney(summary.service_charge);
      document.getElementById("cartTotalVal").textContent = formatMoney(summary.total_amount);
    }

    async function loadCart() {
      try {
        const summary = await apiFetch("/api/cart", { method: "GET" });
        renderSummary(summary);
      } catch (err) {
        showToast(tr("js", "cart_error"), err.message, "danger");
      }
    }

    cartListEl.addEventListener("click", async (e) => {
      const upd = e.target.closest("[data-cart-update]");
      const rem = e.target.closest("[data-cart-remove]");
      try {
        if (upd) {
          const summary = await apiFetch("/api/cart/update", {
            method: "POST",
            body: JSON.stringify({
              line_key: upd.dataset.cartUpdate,
              quantity: Number(upd.dataset.nextQty),
            }),
          });
          renderSummary(summary);
        } else if (rem) {
          const summary = await apiFetch("/api/cart/remove", {
            method: "POST",
            body: JSON.stringify({ line_key: rem.dataset.cartRemove }),
          });
          renderSummary(summary);
        }
      } catch (err) {
        showToast(tr("js", "cart_update_failed"), err.message, "danger");
      }
    });

    document.getElementById("clearCartBtn")?.addEventListener("click", async () => {
      try {
        const summary = await apiFetch("/api/cart/clear", { method: "POST" });
        renderSummary(summary);
        showToast(tr("js", "cart_cleared_title"), tr("js", "cart_cleared_msg"), "dark");
      } catch (err) {
        showToast(tr("js", "cart_error"), err.message, "danger");
      }
    });

    const idemInput = document.getElementById("checkoutIdempotencyKey");
    if (idemInput && !idemInput.value) {
      idemInput.value = (window.crypto?.randomUUID?.() || ("idem-" + Date.now() + "-" + Math.random().toString(16).slice(2))).slice(0, 64);
    }

    document.getElementById("checkoutOrderForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const guestName = document.getElementById("checkoutGuestName")?.value.trim() || "";
      const guestPhone = document.getElementById("checkoutGuestPhone")?.value.trim() || "";
      const notes = document.getElementById("checkoutOrderNotes")?.value.trim() || "";
      const method = document.querySelector("input[name='pay_method']:checked")?.value || "counter_cash";
      const submitBtn = document.getElementById("placeOrderSubmitBtn");
      const idempotencyKey = idemInput?.value || "";

      if (guestName.length < 2) {
        showToast(tr("js", "guest_name_req_title"), tr("errors", "guest_name_min"), "warning");
        return;
      }

      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await apiFetch("/api/orders", {
          method: "POST",
          body: JSON.stringify({
            customer_name: guestName,
            customer_phone: guestPhone,
            notes,
            payment_method: method,
            idempotency_key: idempotencyKey,
          }),
        });
        if (method === "upi" && res.redirect_url) {
          const sep = res.redirect_url.includes("?") ? "&" : "?";
          window.location.href = `${res.redirect_url}${sep}autopay=1`;
          return;
        }
        window.location.href = res.redirect_url;
      } catch (err) {
        showToast(tr("js", "order_failed"), err.message, "danger");
        if (submitBtn) submitBtn.disabled = false;
      }
    });

    loadCart();
  }

  // ---------- Customer Feedback / Issue Request Modal ----------
  function initCustomerRequestForm() {
    const form = document.getElementById("customerRequestForm");
    if (!form) return;
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const request_type = form.querySelector("select[name='request_type']")?.value || "complaint";
      const subject = form.querySelector("input[name='subject']")?.value.trim() || "";
      const message = form.querySelector("textarea[name='message']")?.value.trim() || "";
      const stepper = document.getElementById("liveOrderStepper");
      const order_code = stepper?.dataset?.orderCode || "";
      try {
        const res = await apiFetch("/api/customer-requests", {
          method: "POST",
          body: JSON.stringify({ request_type, subject, message, order_code }),
        });
        const modalEl = document.getElementById("customerRequestModal");
        if (modalEl) bootstrap.Modal.getInstance(modalEl)?.hide();
        form.reset();
        showToast(
          tr("js", "request_sent_title"),
          tr("js", "request_sent_msg", { code: res.request_code }),
          "success"
        );
      } catch (err) {
        showToast(tr("js", "request_failed"), err.message, "danger");
      }
    });
  }

  function initGlobalWaiterResolveActions() {
    if (document.getElementById("kdsTicketsGrid")) return;
    document.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-resolve-waiter]");
      if (!btn) return;
      const callId = btn.dataset.resolveWaiter;
      try {
        await apiFetch(`/api/waiter-calls/${callId}/resolve`, { method: "POST" });
        btn.closest("[data-waiter-badge]")?.remove();
        showToast(tr("js", "alert_resolved_title"), tr("js", "alert_resolved_msg"), "success");
      } catch (err) {
        showToast(tr("js", "update_failed"), err.message, "danger");
      }
    });
  }

  // ---------- Waiter Call Modal ----------
  function initWaiterCallForm() {
    const form = document.getElementById("waiterCallForm");
    if (!form) return;
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const selectEl = form.querySelector("select[name='reason']");
      const reason = selectEl?.value || "Table assistance";
      const reasonLabel = selectEl?.options[selectEl.selectedIndex]?.text || reason;
      const note = form.querySelector("input[name='note']")?.value.trim() || "";
      try {
        const res = await apiFetch("/api/waiter-call", {
          method: "POST",
          body: JSON.stringify({ reason, note }),
        });
        const modalEl = document.getElementById("callWaiterModal");
        if (modalEl) bootstrap.Modal.getInstance(modalEl)?.hide();
        form.reset();
        showToast(
          tr("js", "waiter_notified_title"),
          tr("js", "waiter_notified_msg", { table: res.table_number, reason: reasonLabel }),
          "success"
        );
      } catch (err) {
        showToast(tr("js", "alert_failed"), err.message, "danger");
      }
    });
  }

  // ---------- Bill Request Modal & Resolve Action ----------
  function initBillRequestForm() {
    const modalEl = document.getElementById("requestBillModal");
    const form = document.getElementById("billRequestForm");
    if (modalEl) {
      modalEl.addEventListener("show.bs.modal", (event) => {
        const trigger = event.relatedTarget;
        const orderCodeInput = document.getElementById("billReqOrderCode");
        const tokenInput = document.getElementById("billReqTrackingToken");
        if (orderCodeInput) orderCodeInput.value = trigger?.dataset?.billOrderCode || "";
        if (tokenInput) tokenInput.value = trigger?.dataset?.billTrackingToken || "";
      });
    }
    if (!form) return;
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const paymentPref = form.querySelector("select[name='payment_preference']")?.value || "counter_cash";
      const note = form.querySelector("input[name='note']")?.value.trim() || "";
      const orderCode = document.getElementById("billReqOrderCode")?.value || "";
      const trackingToken = document.getElementById("billReqTrackingToken")?.value || "";
      try {
        const res = await apiFetch("/api/bill-request", {
          method: "POST",
          body: JSON.stringify({
            payment_preference: paymentPref,
            note,
            order_code: orderCode,
            tracking_token: trackingToken,
          }),
        });
        if (modalEl) bootstrap.Modal.getInstance(modalEl)?.hide();
        form.reset();
        showToast(
          tr("js", "bill_sent_title"),
          tr("js", "bill_sent_msg", { table: res.table_number }),
          "success"
        );
      } catch (err) {
        showToast(tr("js", "bill_failed"), err.message, "danger");
      }
    });
  }

  function initBillResolveActions() {
    document.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-resolve-bill]");
      if (!btn) return;
      const reqId = btn.dataset.resolveBill;
      try {
        await apiFetch(`/api/bill-requests/${reqId}/resolve`, { method: "POST" });
        const badge = btn.closest("[data-bill-badge]");
        badge?.remove();

        const kdsList = document.getElementById("kdsBillRequestsList");
        const kdsWrap = document.getElementById("kdsBillRequestsWrap");
        const kdsCount = document.getElementById("kdsBillCount");
        if (kdsList) {
          if (kdsList.children.length === 0) kdsWrap?.classList.add("d-none");
          if (kdsCount) kdsCount.textContent = kdsList.children.length;
        }

        const admList = document.getElementById("adminBillRequestsList");
        const admCount = document.getElementById("adminBillCount");
        if (admList) {
          const remaining = admList.querySelectorAll("[data-bill-badge]").length;
          if (admCount) admCount.textContent = remaining;
          if (remaining === 0) {
            admList.innerHTML = `<p class="small text-muted mb-0" id="adminBillEmpty">${escapeHtml(tr("bill", "none_open"))}</p>`;
          }
        }
        showToast(tr("js", "bill_resolved_title"), tr("js", "bill_resolved_msg"), "success");
      } catch (err) {
        showToast(tr("js", "update_failed"), err.message, "danger");
      }
    });
  }

  // ---------- Kitchen Display System (KDS) ----------
  function initKitchenPanel() {
    const kdsBoard = document.getElementById("kdsTicketsGrid");
    if (!kdsBoard) return;

    const filterBtns = document.querySelectorAll("[data-kds-filter]");
    let currentFilter = "all";

    const colTargets = {
      Pending: document.getElementById("kdsColPending"),
      Preparing: document.getElementById("kdsColPreparing"),
      Ready: document.getElementById("kdsColReady"),
      Completed: document.getElementById("kdsColArchive"),
      Cancelled: document.getElementById("kdsColArchive"),
    };
    const archiveWrap = document.getElementById("kdsArchiveWrap");

    function distributeTicketsToColumns() {
      if (!colTargets.Pending) return;
      [...kdsBoard.querySelectorAll("[data-ticket-card]")].forEach((card) => {
        const st = card.dataset.status || "Pending";
        const target = colTargets[st] || colTargets.Pending;
        if (!target) return;
        const isArchive = st === "Completed" || st === "Cancelled";
        card.className = isArchive ? "col-md-6 col-xl-3 kds-ticket-col" : "kds-ticket-col";
        if (card.parentElement !== target) {
          target.appendChild(card);
        }
      });
    }

    function updateKdsTimers() {
      const now = Date.now();
      kdsBoard.querySelectorAll("[data-ticket-card]").forEach((card) => {
        const pill = card.querySelector("[data-kds-timer]");
        if (!pill) return;
        const st = card.dataset.status;
        if (st === "Completed" || st === "Cancelled") {
          pill.textContent = st;
          pill.classList.remove("is-urgent");
          return;
        }
        const iso = card.dataset.createdUtc;
        if (!iso) return;
        const elapsed = Math.max(0, Math.floor((now - Date.parse(iso)) / 1000));
        if (!Number.isFinite(elapsed)) return;
        const mins = Math.floor(elapsed / 60);
        const secs = elapsed % 60;
        pill.textContent = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
        pill.classList.toggle("is-urgent", mins >= 15);
      });
    }

    function updateCounts() {
      const cards = [...kdsBoard.querySelectorAll("[data-ticket-card]")];
      const counts = { Pending: 0, Preparing: 0, Ready: 0, Completed: 0, Cancelled: 0 };
      cards.forEach((c) => {
        if (counts[c.dataset.status] !== undefined) counts[c.dataset.status]++;
      });
      Object.entries(counts).forEach(([k, v]) => {
        const el = document.getElementById(`kdsCount${k}`);
        if (el) el.textContent = v;
        const colCnt = document.getElementById(`kdsColCount${k}`);
        if (colCnt) colCnt.textContent = v;
      });
    }

    function filterTickets() {
      distributeTicketsToColumns();
      let visibleArchive = 0;
      kdsBoard.querySelectorAll("[data-ticket-card]").forEach((card) => {
        const st = card.dataset.status;
        const show = currentFilter === "all" ? (st === "Pending" || st === "Preparing" || st === "Ready") : st === currentFilter;
        card.classList.toggle("d-none", !show);
        if (show && (st === "Completed" || st === "Cancelled")) visibleArchive++;
      });
      if (colTargets.Pending) {
        ["Pending", "Preparing", "Ready"].forEach((colKey) => {
          const wrap = document.querySelector(`[data-kds-col-wrap="${colKey}"]`);
          if (wrap) {
            const showCol = currentFilter === "all" || currentFilter === colKey;
            wrap.classList.toggle("d-none", !showCol);
            wrap.className = currentFilter === colKey ? "col-12" : "col-lg-4";
          }
        });
      }
      if (archiveWrap) {
        archiveWrap.classList.toggle("d-none", visibleArchive === 0);
      }
      updateCounts();
      updateKdsTimers();
    }

    filterBtns.forEach((btn) => {
      btn.addEventListener("click", () => {
        filterBtns.forEach((b) => b.classList.remove("active", "btn-brand"));
        btn.classList.add("active", "btn-brand");
        currentFilter = btn.dataset.kdsFilter;
        filterTickets();
      });
    });

    const badgeClasses = {
      Pending: "bg-warning text-dark",
      Preparing: "bg-info text-dark",
      Ready: "bg-success text-white",
      Cancelled: "bg-danger text-white",
      Completed: "bg-secondary text-white",
    };

    const nextMap = {
      Pending: { next: "Preparing", label: tr("kitchen", "start_preparing"), cls: "btn-brand", canCancel: true },
      Preparing: { next: "Ready", label: tr("kitchen", "mark_ready"), cls: "btn-success", canCancel: true },
      Ready: { next: "Completed", label: tr("kitchen", "complete_ticket"), cls: "btn-outline-dark", canCancel: false },
      Completed: null,
      Cancelled: null,
    };

    function buildActionsHtml(status) {
      const cfg = nextMap[status];
      if (cfg) {
        const cancelBtn = cfg.canCancel
          ? `<button type="button" class="btn btn-outline-danger btn-sm w-100 fw-semibold rounded-1" data-kds-next-status="Cancelled">
               <i class="bi bi-x-circle me-1"></i>${escapeHtml(tr("kitchen", "cancel_ticket"))}
             </button>`
          : "";
        return `
          <button type="button" class="btn ${cfg.cls} w-100 fw-semibold rounded-1" data-kds-next-status="${cfg.next}">
            <i class="bi bi-arrow-right-circle me-1"></i>${escapeHtml(cfg.label)}
          </button>${cancelBtn}`;
      }
      if (status === "Cancelled") {
        return `<div class="text-center text-danger small py-2 fw-semibold"><i class="bi bi-x-octagon me-1"></i>${escapeHtml(tr("kitchen", "order_cancelled"))}</div>`;
      }
      return `<div class="text-center text-muted small py-2"><i class="bi bi-check2-all me-1"></i>${escapeHtml(tr("kitchen", "order_completed"))}</div>`;
    }

    function applyStatusToCard(card, nextStatus, statusLabelOverride = "") {
      card.dataset.status = nextStatus;
      const ticketBox = card.querySelector(".kds-ticket");
      if (ticketBox) {
        ticketBox.className = ticketBox.className.replace(/status-\w+/g, "").trim() + ` status-${nextStatus}`;
      }
      const localizedStatus = statusLabelOverride || tr("status", nextStatus);
      const badge = card.querySelector("[data-status-badge]");
      if (badge) {
        badge.className = `badge rounded-1 px-2 py-1 ${badgeClasses[nextStatus] || "bg-secondary"}`;
        badge.textContent = localizedStatus;
      }
      const footerWrap = card.querySelector("[data-kds-actions]");
      if (footerWrap) {
        footerWrap.innerHTML = buildActionsHtml(nextStatus);
      }
      return localizedStatus;
    }

    function renderTicketCard(order) {
      const noteLabel = escapeHtml(tr("common", "note"));
      const statusLabel = escapeHtml(order.status_label || tr("status", order.status));
      const itemsHtml = (order.items || [])
        .map(
          (line) => `
          <li class="py-2 border-bottom" style="border-color: var(--df-border) !important;">
            <div class="d-flex gap-2 align-items-start">
              <span class="badge text-white font-mono-num rounded-1 px-2 py-1" style="background: var(--df-dark);">${line.quantity}x</span>
              <div>
                <div class="small fw-bold text-dark">${escapeHtml(line.name)}</div>
                ${line.addons_text ? `<div class="text-muted" style="font-size: 0.75rem;">+ ${escapeHtml(line.addons_text)}</div>` : ""}
                ${line.special_note ? `<div class="text-warning-emphasis fw-semibold" style="font-size: 0.75rem;">${noteLabel}: ${escapeHtml(line.special_note)}</div>` : ""}
              </div>
            </div>
          </li>`
        )
        .join("");

      const actionHtml = buildActionsHtml(order.status);

      const createdIso = escapeHtml(order.created_at_iso || new Date().toISOString());
      return `
        <div class="kds-ticket-col kds-ticket-new" data-ticket-card data-order-code="${escapeHtml(order.order_code)}" data-status="${escapeHtml(order.status)}" data-created-utc="${createdIso}">
          <div class="kds-ticket status-${escapeHtml(order.status)} h-100 d-flex flex-column">
            <div class="p-3 border-bottom d-flex justify-content-between align-items-start gap-2" style="border-color: var(--df-border) !important; background: var(--df-cream);">
              <div>
                <div class="d-flex flex-wrap align-items-center gap-2">
                  <span class="kds-table-badge">${escapeHtml(order.table_number)}</span>
                  <span class="fw-bold font-mono-num text-dark">${escapeHtml(order.order_code)}</span>
                </div>
                <div class="small text-muted mt-2">
                  <i class="bi bi-clock me-1"></i>${escapeHtml(order.placed_at)} &middot; ${escapeHtml(order.customer_name)}
                </div>
              </div>
              <div class="text-end d-flex flex-column align-items-end gap-1">
                <span data-status-badge class="badge rounded-1 px-2 py-1 ${badgeClasses[order.status] || "bg-secondary"}">${statusLabel}</span>
                <span class="kds-timer-pill" data-kds-timer>00:00</span>
              </div>
            </div>
            <div class="p-3 flex-grow-1">
              <ul class="list-unstyled mb-3">${itemsHtml}</ul>
              ${order.notes
          ? `<div class="rounded-1 p-2 small border" style="background: var(--df-cream); border-color: #d97706 !important; color: var(--df-ink);">
                       <i class="bi bi-exclamation-triangle-fill text-warning me-1"></i><strong>${noteLabel}:</strong> ${escapeHtml(order.notes)}
                     </div>`
          : ""
        }
            </div>
            <div class="p-3 pt-0 d-flex flex-column gap-2" data-kds-actions>${actionHtml}</div>
          </div>
        </div>
      `;
    }

    kdsBoard.addEventListener("click", async (e) => {
      const actionBtn = e.target.closest("[data-kds-next-status]");
      if (!actionBtn) return;

      const card = actionBtn.closest("[data-ticket-card]");
      const nextStatus = actionBtn.dataset.kdsNextStatus;
      const orderCode = card.dataset.orderCode;

      actionBtn.disabled = true;
      try {
        const res = await apiFetch(`/api/orders/${encodeURIComponent(orderCode)}/status`, {
          method: "POST",
          body: JSON.stringify({ status: nextStatus }),
        });

        const localizedStatus = applyStatusToCard(card, nextStatus, res.status_label || "");
        showToast(
          tr("js", "kitchen_updated_title"),
          tr("js", "kitchen_updated_msg", { code: orderCode, status: localizedStatus }),
          nextStatus === "Cancelled" ? "warning" : "success"
        );
        filterTickets();
      } catch (err) {
        actionBtn.disabled = false;
        showToast(tr("js", "update_failed"), err.message, "danger");
      }
    });

    const waiterWrap = document.getElementById("kdsWaiterCallsWrap");
    const waiterList = document.getElementById("kdsWaiterCallsList");
    const waiterCountEl = document.getElementById("kdsWaiterCount");
    const billWrap = document.getElementById("kdsBillRequestsWrap");
    const billList = document.getElementById("kdsBillRequestsList");
    const billCountEl = document.getElementById("kdsBillCount");

    waiterList?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-resolve-waiter]");
      if (!btn) return;
      const callId = btn.dataset.resolveWaiter;
      try {
        await apiFetch(`/api/waiter-calls/${callId}/resolve`, { method: "POST" });
        btn.closest("[data-waiter-badge]")?.remove();
        if (waiterList.children.length === 0) waiterWrap?.classList.add("d-none");
        if (waiterCountEl) waiterCountEl.textContent = waiterList.children.length;
        showToast(tr("js", "alert_resolved_title"), tr("js", "alert_resolved_msg"), "success");
      } catch (err) {
        showToast(tr("js", "update_failed"), err.message, "danger");
      }
    });

    async function pollKitchenFeed() {
      try {
        const feed = await apiFetch("/api/kitchen/orders", { method: "GET" });
        const existingCards = new Map(
          [...kdsBoard.querySelectorAll("[data-ticket-card]")].map((el) => [el.dataset.orderCode, el])
        );
        const feedCodes = new Set();
        let newArrived = 0;
        let statusChanged = false;

        (feed.orders || []).forEach((order) => {
          feedCodes.add(order.order_code);
          const existing = existingCards.get(order.order_code);
          if (!existing) {
            kdsBoard.insertAdjacentHTML("afterbegin", renderTicketCard(order));
            newArrived++;
          } else if (existing.dataset.status !== order.status) {
            applyStatusToCard(existing, order.status, order.status_label || "");
            statusChanged = true;
          }
        });

        existingCards.forEach((cardEl, code) => {
          if (!feedCodes.has(code)) {
            cardEl.remove();
            statusChanged = true;
          }
        });

        if (newArrived > 0) {
          showToast(
            tr("js", "new_order_title"),
            tr("js", "new_order_msg", { count: newArrived }),
            "warning"
          );
        }
        if (newArrived > 0 || statusChanged) {
          filterTickets();
        }
        if (waiterList && waiterWrap) {
          const calls = feed.waiter_calls || [];
          const doneLabel = escapeHtml(tr("kitchen", "done_btn"));
          waiterWrap.classList.toggle("d-none", calls.length === 0);
          if (waiterCountEl) waiterCountEl.textContent = calls.length;
          waiterList.innerHTML = calls
            .map(
              (c) => `
              <span data-waiter-badge class="badge border text-dark px-3 py-2 fw-normal d-inline-flex align-items-center gap-2" style="background: var(--df-cream); border-color: var(--df-border) !important;">
                <span>
                  <strong class="text-dark">${escapeHtml(c.table_number)}</strong>: ${escapeHtml(c.reason)}
                  ${c.note ? `<span class="text-muted">(${escapeHtml(c.note)})</span>` : ""}
                  <span class="text-muted ms-1">(${escapeHtml(c.time)})</span>
                </span>
                <button type="button" class="btn btn-xs btn-brand py-0 px-2 rounded-1 fw-semibold" style="font-size: 0.72rem;" data-resolve-waiter="${c.id}">
                  ${doneLabel}
                </button>
              </span>`
            )
            .join("");
        }
        if (billList && billWrap) {
          const bills = feed.bill_requests || [];
          const billDoneLabel = escapeHtml(tr("bill", "mark_delivered"));
          billWrap.classList.toggle("d-none", bills.length === 0);
          if (billCountEl) billCountEl.textContent = bills.length;
          billList.innerHTML = bills
            .map(
              (b) => `
              <span data-bill-badge class="badge border text-dark px-3 py-2 fw-normal d-inline-flex align-items-center gap-2" style="background: var(--df-cream); border-color: var(--df-border) !important;">
                <span>
                  <strong class="text-dark">${escapeHtml(b.table_number)}</strong>
                  ${b.order_code ? `(${escapeHtml(b.order_code)})` : ""}
                  &middot; ${escapeHtml(b.payment_preference)}
                  ${b.note ? `&middot; ${escapeHtml(b.note)}` : ""}
                  <span class="text-muted ms-1">(${escapeHtml(b.time)})</span>
                </span>
                <button type="button" class="btn btn-xs btn-brand py-0 px-2 rounded-1 fw-semibold" style="font-size: 0.72rem;" data-resolve-bill="${b.id}">
                  ${billDoneLabel}
                </button>
              </span>`
            )
            .join("");
        }
      } catch (_) { }
    }

    const kdsConnEl = document.getElementById("kdsConnStatus");
    const kdsSoundBtn = document.getElementById("kdsSoundToggle");
    let kdsSoundEnabled = !(kdsSoundBtn && kdsSoundBtn.innerHTML.includes("bi-volume-mute"));
    let kdsFallbackTimer = null;
    let kdsSocket = null;

    function playKdsChime() {
      if (!kdsSoundEnabled) return;
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "triangle";
        osc.frequency.setValueAtTime(784, ctx.currentTime);
        gain.gain.setValueAtTime(0.08, ctx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.3);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.31);
      } catch (_) { }
    }

    function setKdsConnStatus(state) {
      if (!kdsConnEl) return;
      kdsConnEl.dataset.state = state;
      if (state === "connected") {
        kdsConnEl.className = "badge bg-success rounded-1 px-2 py-1";
        kdsConnEl.innerHTML = '<i class="bi bi-wifi me-1"></i>Connected';
      } else if (state === "offline") {
        kdsConnEl.className = "badge bg-danger rounded-1 px-2 py-1";
        kdsConnEl.innerHTML = '<i class="bi bi-wifi-off me-1"></i>Offline';
      } else {
        kdsConnEl.className = "badge bg-warning text-dark rounded-1 px-2 py-1";
        kdsConnEl.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>Reconnecting...';
      }
    }

    function startKdsFallbackPolling() {
      if (kdsFallbackTimer) return;
      kdsFallbackTimer = setInterval(pollKitchenFeed, 3000);
    }

    function stopKdsFallbackPolling() {
      if (!kdsFallbackTimer) return;
      clearInterval(kdsFallbackTimer);
      kdsFallbackTimer = null;
    }

    kdsSoundBtn?.addEventListener("click", async () => {
      try {
        const res = await apiFetch("/kitchen/api/sound", { method: "POST" });
        kdsSoundEnabled = Boolean(res.sound_enabled);
        kdsSoundBtn.innerHTML = kdsSoundEnabled
          ? '<i class="bi bi-volume-up"></i>'
          : '<i class="bi bi-volume-mute"></i>';
      } catch (_) { }
    });

    window.addEventListener("offline", () => {
      setKdsConnStatus("offline");
      startKdsFallbackPolling();
    });

    window.addEventListener("online", () => {
      setKdsConnStatus("reconnecting");
      pollKitchenFeed();
      if (kdsSocket && !kdsSocket.connected) kdsSocket.connect();
    });

    filterTickets();
    setInterval(updateKdsTimers, 1000);

    if (typeof window.io === "function") {
      kdsSocket = window.io("/kitchen", {
        transports: ["websocket", "polling"],
        reconnection: true,
        reconnectionDelay: 800,
        reconnectionDelayMax: 3000,
      });

      kdsSocket.on("connect", () => {
        setKdsConnStatus("connected");
        stopKdsFallbackPolling();
        kdsSocket.emit("join_kitchen_display");
        pollKitchenFeed();
      });

      kdsSocket.on("disconnect", () => {
        setKdsConnStatus(navigator.onLine ? "reconnecting" : "offline");
        startKdsFallbackPolling();
      });

      kdsSocket.on("connect_error", () => {
        setKdsConnStatus(navigator.onLine ? "reconnecting" : "offline");
        startKdsFallbackPolling();
      });

      kdsSocket.io.on("reconnect_attempt", () => {
        setKdsConnStatus("reconnecting");
      });

      kdsSocket.on("new_kitchen_order", (order) => {
        if (!order || !order.order_code) return;
        const existing = kdsBoard.querySelector(`[data-ticket-card][data-order-code="${CSS.escape(order.order_code)}"]`);
        if (!existing) {
          kdsBoard.insertAdjacentHTML("afterbegin", renderTicketCard(order));
          filterTickets();
          playKdsChime();
          showToast(
            tr("js", "new_order_title"),
            tr("js", "new_order_msg", { count: 1 }),
            "warning"
          );
        }
      });

      kdsSocket.on("kitchen_order_status_updated", (order) => {
        if (!order || !order.order_code) return;
        const existing = kdsBoard.querySelector(`[data-ticket-card][data-order-code="${CSS.escape(order.order_code)}"]`);
        if (!existing) {
          kdsBoard.insertAdjacentHTML("afterbegin", renderTicketCard(order));
          filterTickets();
          return;
        }
        if (existing.dataset.status !== order.status) {
          applyStatusToCard(existing, order.status, order.status_label || "");
          filterTickets();
        }
      });

      kdsSocket.on("kitchen_feed_refresh", () => {
        pollKitchenFeed();
      });
    } else {
      setKdsConnStatus("offline");
      startKdsFallbackPolling();
    }
  }

  // ---------- Customer Order-Ready Alerts Across All Guest Pages ----------
  function initCustomerReadyAlerts() {
    const banner = document.getElementById("orderReadyBanner");
    if (!banner) return;

    const textEl = document.getElementById("orderReadyBannerText");
    const linkEl = document.getElementById("orderReadyBannerLink");
    const SEEN_KEY = "df_ready_notified_orders_v1";

    async function checkReady() {
      try {
        const res = await apiFetch("/api/customer/order-alerts", { method: "GET" });
        const readyOrders = res.ready_orders || [];
        if (readyOrders.length === 0) {
          banner.classList.add("d-none");
          return;
        }
        const first = readyOrders[0];
        if (textEl) {
          textEl.textContent = tr("js", "order_ready_msg", {
            code: first.order_code,
            table: first.table_number,
          });
        }
        if (linkEl && first.tracking_url) {
          linkEl.href = first.tracking_url;
        }
        banner.classList.remove("d-none");

        let seen = [];
        try {
          seen = JSON.parse(localStorage.getItem(SEEN_KEY) || "[]");
        } catch (_) {
          seen = [];
        }
        readyOrders.forEach((ro) => {
          if (!seen.includes(ro.order_code)) {
            seen.push(ro.order_code);
            showToast(
              tr("js", "order_ready_title"),
              tr("js", "order_ready_msg", { code: ro.order_code, table: ro.table_number }),
              "success"
            );
          }
        });
        localStorage.setItem(SEEN_KEY, JSON.stringify(seen.slice(-20)));
      } catch (_) { }
    }

    checkReady();
    setInterval(checkReady, 5000);
  }

  // ---------- Live Customer Order Status Polling ----------
  function initLiveOrderTracking() {
    const stepper = document.getElementById("liveOrderStepper");
    if (!stepper) return;

    const orderCode = stepper.dataset.orderCode;
    const trackingToken = stepper.dataset.trackingToken || "";
    const badgeEl = document.getElementById("liveOrderStatusBadge");
    const stages = ["Pending", "Preparing", "Ready", "Completed"];
    const badgeClasses = {
      Pending: "bg-warning text-dark",
      Preparing: "bg-info text-dark",
      Ready: "bg-success",
      Completed: "bg-secondary",
    };

    async function refreshOrderStatus() {
      try {
        const qs = trackingToken ? `?token=${encodeURIComponent(trackingToken)}` : "";
        const data = await apiFetch(`/api/orders/${encodeURIComponent(orderCode)}${qs}`, {
          method: "GET",
          headers: trackingToken ? { "X-Order-Token": trackingToken } : {},
        });
        const status = data.status;
        if (stepper.dataset.currentStatus !== status) {
          stepper.dataset.currentStatus = status;
          const localizedStatus = data.status_label || tr("status", status);
          if (badgeEl) {
            badgeEl.className = `badge rounded-1 px-3 py-2 fs-6 ${badgeClasses[status] || "bg-secondary"}`;
            badgeEl.textContent = localizedStatus;
          }
          const idx = stages.indexOf(status);
          stepper.querySelectorAll("[data-step-stage]").forEach((node, i) => {
            node.classList.remove("completed", "active");
            if (i < idx) node.classList.add("completed");
            else if (i === idx) node.classList.add("active");
          });
          showToast(
            tr("js", "status_updated_title"),
            tr("js", "status_updated_msg", { code: orderCode, status: localizedStatus }),
            "success"
          );
        }
      } catch (_) { }
    }

    setInterval(refreshOrderStatus, 4000);
  }

  // ---------- Direct UPI & Razorpay Verification Flow ----------
  function initUpiPaymentFlow() {
    const openBtn = document.getElementById("openUpiPayModalBtn");
    const modalEl = document.getElementById("upiPayModal");
    if (!openBtn || !modalEl) return;

    const orderCode = openBtn.dataset.upiOrderCode || "";
    const token = openBtn.dataset.upiToken || "";
    const statusAlert = document.getElementById("upiLiveStatusAlert");
    const payBadge = document.getElementById("orderPaymentBadge");
    const viewInvoiceBtn = document.getElementById("viewInvoiceBtn");
    const modalInvoiceLink = document.getElementById("upiModalInvoiceLink");
    const qrImg = document.getElementById("upiQrImage");
    const vpaEl = document.getElementById("upiVpaDisplay");
    const txnEl = document.getElementById("upiTxnRefDisplay");
    const amtEl = document.getElementById("upiAmountDisplay");
    const rzpWrap = document.getElementById("upiRazorpayWrap");
    const rzpBtn = document.getElementById("upiRazorpayBtn");
    const qrFallbackSection = document.getElementById("upiQrFallbackSection");

    let activeInitData = null;
    let pollTimer = null;
    let launchedExternalApp = false;
    let pageHiddenOnLaunch = false;

    function applyPaymentStatusUI(status, message, invoiceUrl) {
      if (payBadge) {
        let cls = "bg-light text-dark border";
        if (status === "Paid") cls = "bg-success-subtle text-success border border-success-subtle";
        else if (status === "Failed" || status === "Cancelled" || status === "Expired") cls = "bg-danger-subtle text-danger border border-danger-subtle";
        else if (String(status).includes("Pending")) cls = "bg-warning-subtle text-warning-emphasis border border-warning-subtle";
        payBadge.className = `badge rounded-1 ${cls}`;
        payBadge.textContent = tr("payment_status", status) || status;
      }

      if (statusAlert && message) {
        let alertCls = "alert-info";
        if (status === "Paid") alertCls = "alert-success";
        else if (status === "Failed" || status === "Cancelled" || status === "Expired") alertCls = "alert-danger";
        else if (status === "Pending Verification") alertCls = "alert-warning";
        statusAlert.className = `alert ${alertCls} py-2 small mb-3`;
        statusAlert.textContent = message;
      }

      if (status === "Paid") {
        if (pollTimer) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
        openBtn.classList.add("d-none");
        if (viewInvoiceBtn) {
          if (invoiceUrl) viewInvoiceBtn.href = invoiceUrl;
          viewInvoiceBtn.classList.remove("d-none");
        }
        if (modalInvoiceLink) {
          if (invoiceUrl) modalInvoiceLink.href = invoiceUrl;
          modalInvoiceLink.classList.remove("d-none");
        }
      } else if (status === "Failed" || status === "Cancelled" || status === "Expired") {
        openBtn.innerHTML = `<i class="bi bi-qr-code-scan me-1"></i>${tr("track", "retry_upi") || "Retry UPI Payment"}`;
      }
    }

    async function fetchPaymentStatus() {
      try {
        const qs = token ? `?token=${encodeURIComponent(token)}` : "";
        const st = await apiFetch(`/api/payments/upi/status/${encodeURIComponent(orderCode)}${qs}`, {
          method: "GET",
          headers: token ? { "X-Order-Token": token } : {},
        });
        if (st.payment_status === "Paid") {
          applyPaymentStatusUI("Paid", tr("upi", "verified_paid_desc"), st.invoice_url);
        } else if (st.payment_status === "Cancelled") {
          applyPaymentStatusUI("Cancelled", st.failure_reason || tr("upi", "status_cancelled_desc"));
        } else if (st.payment_status === "Expired") {
          applyPaymentStatusUI("Expired", st.failure_reason || tr("upi", "status_expired_desc"));
        } else if (st.payment_status === "Failed") {
          applyPaymentStatusUI("Failed", st.failure_reason || tr("upi", "status_failed_desc"));
        }
      } catch (_) { }
    }

    async function initiateUpiSession() {
      applyPaymentStatusUI("Pending Verification", tr("upi", "status_waiting"));
      try {
        const data = await apiFetch("/api/payments/upi/initiate", {
          method: "POST",
          body: JSON.stringify({ order_code: orderCode, token }),
        });
        activeInitData = data;
        if (data.already_paid) {
          applyPaymentStatusUI("Paid", tr("upi", "verified_paid_desc"), data.invoice_url);
          return;
        }
        if (amtEl && data.amount_formatted) amtEl.textContent = formatMoney(data.amount_formatted);
        if (txnEl && data.txn_ref) txnEl.textContent = data.txn_ref;
        if (vpaEl && data.vpa) vpaEl.textContent = data.vpa;
        if (qrImg && data.qr_data_url) {
          qrImg.src = data.qr_data_url;
          qrImg.classList.remove("d-none");
        }
        const links = data.upi_links || {};
        const mapIds = {
          upiLinkGpay: links.gpay || links.generic || "#",
          upiLinkPhonepe: links.phonepe || links.generic || "#",
          upiLinkPaytm: links.paytm || links.generic || "#",
          upiLinkBhim: links.bhim || links.generic || "#",
          upiLinkOther: links.other || links.generic || "#",
        };
        Object.entries(mapIds).forEach(([id, href]) => {
          const el = document.getElementById(id);
          if (el) el.setAttribute("href", href);
        });
        if (rzpWrap && data.mode === "razorpay" && data.razorpay) {
          rzpWrap.classList.remove("d-none");
        } else if (rzpWrap) {
          rzpWrap.classList.add("d-none");
        }
        const isMobile = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
        if (!isMobile && qrFallbackSection) {
          qrFallbackSection.classList.add("border-success", "border-2");
        }
      } catch (err) {
        applyPaymentStatusUI("Failed", err.message);
      }
    }

    async function reportClientOutcome(outcome, reason = "") {
      try {
        const resp = await fetch("/api/payments/upi/client-return", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRFToken": getCsrfToken(),
          },
          body: JSON.stringify({ order_code: orderCode, token, outcome, reason }),
        });
        const data = await resp.json();
        if (data.status === "Paid") {
          applyPaymentStatusUI("Paid", tr("upi", "verified_paid_desc"), data.invoice_url);
        } else if (data.status === "Cancelled") {
          applyPaymentStatusUI("Cancelled", data.message || tr("upi", "status_cancelled_desc"));
        } else if (data.status === "Failed") {
          applyPaymentStatusUI("Failed", data.message || tr("upi", "status_failed_desc"));
        } else {
          applyPaymentStatusUI("Pending Verification", data.message || tr("upi", "pending_verification_desc"));
        }
      } catch (_) { }
    }

    function openModalAndInit() {
      const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
      modal.show();
      initiateUpiSession();
      if (!pollTimer) {
        pollTimer = setInterval(fetchPaymentStatus, 3500);
      }
    }

    openBtn.addEventListener("click", openModalAndInit);

    modalEl.querySelectorAll(".upi-intent-link").forEach((link) => {
      link.addEventListener("click", () => {
        const appName = link.dataset.upiApp || "other";
        fetch("/api/payments/upi/app-select", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": getCsrfToken() },
          body: JSON.stringify({ order_code: orderCode, token, upi_app: appName }),
        }).catch(() => { });
        launchedExternalApp = true;
        pageHiddenOnLaunch = false;
        setTimeout(() => {
          if (launchedExternalApp && !pageHiddenOnLaunch) {
            // No installed UPI app intercepted the intent on this device -> highlight QR fallback
            launchedExternalApp = false;
            if (qrFallbackSection) qrFallbackSection.classList.add("border-warning", "border-2");
            applyPaymentStatusUI("Pending Verification", tr("upi", "no_app_fallback_hint"));
          }
        }, 2200);
      });
    });

    document.addEventListener("visibilitychange", () => {
      if (!launchedExternalApp) return;
      if (document.hidden) {
        pageHiddenOnLaunch = true;
      } else if (pageHiddenOnLaunch) {
        launchedExternalApp = false;
        reportClientOutcome("returned");
        fetchPaymentStatus();
      }
    });

    document.getElementById("copyUpiVpaBtn")?.addEventListener("click", async () => {
      const text = vpaEl?.textContent?.trim() || "";
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        showToast(tr("upi", "copied") || "UPI ID copied", text, "success");
      } catch (_) { }
    });

    document.getElementById("upiCheckReturnBtn")?.addEventListener("click", async () => {
      await reportClientOutcome("returned");
      await fetchPaymentStatus();
    });

    document.getElementById("upiCancelBtn")?.addEventListener("click", () => {
      reportClientOutcome("cancelled", "Cancelled by customer in UPI drawer.");
    });

    document.getElementById("upiFailBtn")?.addEventListener("click", () => {
      reportClientOutcome("failed", "Customer reported failed transaction in UPI app.");
    });

    rzpBtn?.addEventListener("click", async () => {
      if (!activeInitData?.razorpay) return;
      const rzpCfg = activeInitData.razorpay;
      if (typeof window.Razorpay !== "function") {
        await new Promise((resolve, reject) => {
          const s = document.createElement("script");
          s.src = "https://checkout.razorpay.com/v1/checkout.js";
          s.onload = resolve;
          s.onerror = () => reject(new Error("Could not load Razorpay Checkout SDK."));
          document.head.appendChild(s);
        }).catch((err) => {
          applyPaymentStatusUI("Failed", err.message);
        });
      }
      if (typeof window.Razorpay !== "function") return;

      const rzp = new window.Razorpay({
        key: rzpCfg.key_id,
        amount: rzpCfg.amount,
        currency: rzpCfg.currency || "INR",
        name: rzpCfg.name,
        description: rzpCfg.description,
        order_id: rzpCfg.order_id,
        method: { upi: true, card: false, netbanking: false, wallet: false },
        handler: async (response) => {
          try {
            const verifyRes = await apiFetch("/api/payments/upi/verify", {
              method: "POST",
              body: JSON.stringify({
                order_code: orderCode,
                token,
                razorpay_order_id: response.razorpay_order_id,
                razorpay_payment_id: response.razorpay_payment_id,
                razorpay_signature: response.razorpay_signature,
              }),
            });
            applyPaymentStatusUI("Paid", tr("upi", "verified_paid_desc"), verifyRes.invoice_url);
          } catch (err) {
            applyPaymentStatusUI("Failed", err.message);
          }
        },
        modal: {
          ondismiss: () => {
            reportClientOutcome("cancelled", "Razorpay Checkout dismissed by customer.");
          },
        },
      });
      rzp.on("payment.failed", (resp) => {
        reportClientOutcome("failed", resp?.error?.description || "Razorpay UPI payment failed.");
      });
      rzp.open();
    });

    const params = new URLSearchParams(window.location.search);
    if (params.get("autopay") === "1") {
      openModalAndInit();
    } else if (payBadge && String(payBadge.textContent || "").trim() === (tr("payment_status", "Pending Verification") || "Pending Verification")) {
      pollTimer = setInterval(fetchPaymentStatus, 4500);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    initModalStackingGuard();
    initLanguageControls();
    bindQuickAddButtons();
    initMenuFilters();
    initFoodDetails();
    initCartPage();
    initWaiterCallForm();
    initCustomerRequestForm();
    initBillRequestForm();
    initBillResolveActions();
    initGlobalWaiterResolveActions();
    initKitchenPanel();
    initLiveOrderTracking();
    initUpiPaymentFlow();
    initCustomerReadyAlerts();
  });
})();
