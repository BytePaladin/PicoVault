(() => {
  "use strict";

  const THEME_STORAGE_KEY = "picovault_theme_v8";
  const POLL_INTERVAL_MS = 2500;

  const state = {
    user: null,
    snapshot: null,
    adminUsers: [],
    activeTab: "dashboard",
    eventFilter: "all",
    revealPickupPin: {},
    dismissedEmptyDropAt: {},
    pollTimer: null,
    syncOk: false,
  };

  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatTime(iso) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function showToast(message, type = "info") {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${type === "ok" ? "ok" : type === "err" ? "err" : ""}`;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function apiFetch(path, options = {}) {
    const res = await fetch(path, {
      credentials: "same-origin",
      headers: {
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
      ...options,
    });

    let data = {};
    try {
      data = await res.json();
    } catch {
      data = {};
    }

    if (!res.ok) {
      const err = new Error(data.error || `Request failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // ---------------------------------------------------------------------------
  // Theme & Tabs
  // ---------------------------------------------------------------------------
  function initTheme() {
    const theme = localStorage.getItem(THEME_STORAGE_KEY) || "dark";
    document.documentElement.setAttribute("data-theme", theme);
    $("themeToggleBtn").textContent = theme === "dark" ? "☀" : "🌙";
  }

  function toggleTheme() {
    const next = (document.documentElement.getAttribute("data-theme") || "dark") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem(THEME_STORAGE_KEY, next);
    $("themeToggleBtn").textContent = next === "dark" ? "☀" : "🌙";
  }

  function switchTab(tabName) {
    if (tabName === "admin" && state.user?.role !== "admin") return;
    state.activeTab = tabName;
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-tab") === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `tab-${tabName}`);
    });
    if (tabName === "admin" && state.user?.role === "admin") {
      loadAdminUsers();
    }
  }

  // ---------------------------------------------------------------------------
  // Auth & Polling
  // ---------------------------------------------------------------------------
  async function checkSession() {
    try {
      const res = await apiFetch("/api/auth/me");
      onAuthenticated(res.user);
    } catch {
      onLoggedOut();
    }
  }

  function onAuthenticated(user) {
    state.user = user;
    $("loginView").classList.add("hidden");
    $("appShell").classList.remove("hidden");
    $("adminNavTab").classList.toggle("hidden", user.role !== "admin");
    renderUserHeader();
    startPolling();
    refreshSnapshot();
  }

  function onLoggedOut() {
    stopPolling();
    state.user = null;
    state.snapshot = null;
    state.adminUsers = [];
    state.activeTab = "dashboard";
    $("appShell").classList.add("hidden");
    $("loginView").classList.remove("hidden");
    $("loginPassword").value = "";
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(() => {
      if (!document.hidden && state.user) {
        refreshSnapshot();
      }
    }, POLL_INTERVAL_MS);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function refreshSnapshot() {
    if (!state.user) return;
    try {
      const data = await apiFetch("/api/kiosk/snapshot");
      state.snapshot = data;
      state.syncOk = true;
      renderAll();
    } catch (err) {
      state.syncOk = false;
      if (err.status === 401 || err.status === 403) {
        onLoggedOut();
        return;
      }
      renderTopbar();
    }
  }

  async function loadAdminUsers() {
    if (state.user?.role !== "admin") return;
    try {
      const data = await apiFetch("/api/admin/users");
      state.adminUsers = data.users || [];
      renderAdminUsers();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  // ---------------------------------------------------------------------------
  // Renderers
  // ---------------------------------------------------------------------------
  function renderUserHeader() {
    const u = state.user;
    if (!u) return;
    $("userIdentityLabel").textContent = `Flat ${u.flat_no} · ${u.account_number} · ${u.role.toUpperCase()}`;
    $("mustChangeBanner").classList.toggle("hidden", !u.must_change_password);
    $("accAccountNumber").value = u.account_number;
    $("accFlatNo").value = u.flat_no;
    $("accRole").value = u.role.toUpperCase();
    $("accUsername").value = u.username;
  }

  function renderTopbar() {
    const isAdmin = state.user?.role === "admin";
    const syncEl = $("syncStatusPill");
    syncEl.className = `pill ${state.syncOk ? "pill-ok" : "pill-warn"}`;
    syncEl.innerHTML = `<span class="dot"></span><span>${
      state.syncOk ? (isAdmin ? "Sync: Live" : "Live") : isAdmin ? "Sync: Retrying" : "Reconnecting"
    }</span>`;

    const kiosk = state.snapshot?.kiosk;
    const lwtEl = $("lwtStatusPill");
    lwtEl.className = "pill";
    const deviceLabel = isAdmin ? "Pico W" : "Kiosk";
    if (kiosk?.lwt_status === "online") {
      lwtEl.classList.add("pill-ok");
      lwtEl.innerHTML = `<span class="dot"></span><span>${deviceLabel}: Online</span>`;
    } else if (kiosk?.lwt_status === "offline") {
      lwtEl.classList.add("pill-danger");
      lwtEl.innerHTML = `<span class="dot"></span><span>${deviceLabel}: Offline${isAdmin ? " (LWT)" : ""}</span>`;
    } else {
      lwtEl.innerHTML = `<span class="dot"></span><span>${deviceLabel}: ${isAdmin ? "Unknown" : "Connecting"}</span>`;
    }

    const tempEl = $("tempStatusPill");
    tempEl.className = "pill";
    const temp = kiosk?.telemetry?.temp_c;
    const tempPrefix = isAdmin ? "DS18B20" : "Temp";
    if (typeof temp === "number") {
      tempEl.textContent = `${tempPrefix}: ${temp.toFixed(1)} °C`;
      tempEl.classList.add(kiosk.telemetry.overheat_alert ? "pill-danger" : "pill-ok");
    } else {
      tempEl.textContent = `${tempPrefix}: --.- °C`;
    }

    if ($("dashboardHintText")) {
      $("dashboardHintText").textContent = isAdmin
        ? "Physical 4×4 keypad unlock only · Reservations bound to resident Flat #"
        : "Enter your PIN on the kiosk keypad to unlock · Reservations are linked to your flat";
    }
    if ($("eventLogTitle")) {
      $("eventLogTitle").textContent = isAdmin ? "Hardware & Security Event Log" : "Activity Log";
    }

    const activeCount = (state.snapshot?.bookings || []).filter(
      (b) => b.is_mine && (b.status === "RESERVED" || b.status === "OCCUPIED")
    ).length;
    const badge = $("myBookingsBadge");
    badge.textContent = String(activeCount);
    badge.classList.toggle("hidden", activeCount === 0);
  }

  function renderAlerts() {
    const container = $("alertBanners");
    const kiosk = state.snapshot?.kiosk;
    if (!kiosk) {
      container.innerHTML = "";
      return;
    }

    const isAdmin = state.user?.role === "admin";
    const banners = [];

    if (kiosk.telemetry?.overheat_alert) {
      banners.push(`
        <div class="alert-banner">
          <div>
            <div class="alert-banner-title">${
              isAdmin
                ? `OVERHEAT ALERT · DS18B20 ${Number(kiosk.telemetry.temp_c).toFixed(1)} °C (≥ 32.0 °C)`
                : `High Kiosk Temperature · ${Number(kiosk.telemetry.temp_c).toFixed(1)} °C`
            }</div>
            <div class="small">${
              isAdmin
                ? "Internal kiosk enclosure exceeded safe threshold for perishable deliveries."
                : "Locker interior is warm; please retrieve perishable deliveries promptly."
            }</div>
          </div>
        </div>
      `);
    }

    if (kiosk.security?.keypad_locked) {
      banners.push(`
        <div class="alert-banner">
          <div>
            <div class="alert-banner-title">${
              isAdmin
                ? `BAD_PIN_LOCKOUT · 4×4 Keypad Locked (${kiosk.security.keypad_lockout_remaining_s}s)`
                : `Keypad Temporarily Locked (${kiosk.security.keypad_lockout_remaining_s}s)`
            }</div>
            <div class="small">${
              isAdmin
                ? "3 consecutive wrong PINs detected. ESP32-S3 captured an intruder snapshot."
                : "Too many wrong PIN attempts on the kiosk keypad. Please wait before trying again."
            }</div>
          </div>
        </div>
      `);
    }

    for (const bid of ["1", "2"]) {
      const box = kiosk.boxes?.[bid];
      if (!box) continue;

      if (box.tamper_alert) {
        banners.push(`
          <div class="alert-banner">
            <div>
              <div class="alert-banner-title">${
                isAdmin ? `FORCED_OPEN_TAMPER · Box ${bid}` : `Security Alert · Box ${bid}`
              }</div>
              <div class="small">${
                isAdmin
                  ? "MC-38 reed switch opened while SG90 was locked (0°)."
                  : "Compartment door opened unexpectedly. Building admin has been notified."
              }</div>
            </div>
            ${
              isAdmin
                ? `<button class="btn btn-danger btn-sm" data-clear-tamper="${bid}" type="button">Clear Tamper</button>`
                : `<span class="small muted">Admin clearance required</span>`
            }
          </div>
        `);
      }

      if (box.last_empty_drop_at && state.dismissedEmptyDropAt[bid] !== box.last_empty_drop_at) {
        banners.push(`
          <div class="alert-banner warning">
            <div>
              <div class="alert-banner-title">${
                isAdmin ? `EMPTY_DROP_REJECTED · Box ${bid}` : `No Parcel Detected · Box ${bid}`
              }</div>
              <div class="small">${
                isAdmin
                  ? `Door closed with TCRT5000 ADC=${Number(box.adc_raw).toLocaleString()} (&gt; 30,000 empty). Reservation kept active.`
                  : "Door was closed without a parcel inside. Your reservation stays active."
              }</div>
            </div>
            <button class="btn btn-secondary btn-sm" data-dismiss-empty="${bid}" type="button">Dismiss</button>
          </div>
        `);
      }
    }

    container.innerHTML = banners.join("");

    container.querySelectorAll("[data-clear-tamper]").forEach((btn) => {
      btn.addEventListener("click", () => handleClearTamper(Number(btn.getAttribute("data-clear-tamper"))));
    });
    container.querySelectorAll("[data-dismiss-empty]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bid = btn.getAttribute("data-dismiss-empty");
        state.dismissedEmptyDropAt[bid] = kiosk.boxes[bid].last_empty_drop_at;
        renderAlerts();
      });
    });
  }

  function renderBoxes() {
    const kiosk = state.snapshot?.kiosk;
    const isAdmin = state.user?.role === "admin";
    const myBookings = state.snapshot?.bookings || [];

    for (const bid of [1, 2]) {
      const box = kiosk?.boxes?.[String(bid)] || {
        box_id: bid,
        status: "AVAILABLE",
        servo_angle: 0,
        door_open: false,
        parcel_present: false,
        adc_raw: 58000,
        tamper_alert: false,
        unlock_session: null,
        flat_no: null,
        perishable: false,
        photo_count: 0,
      };

      $(`boxCard${bid}`).classList.toggle("tampered", Boolean(box.tamper_alert));
      const statusEl = $(`box${bid}Status`);
      statusEl.textContent = box.status;
      statusEl.className = `status-badge status-${box.status.toLowerCase()}`;

      const summaryEl = $(`box${bid}Booking`);
      if (box.status === "AVAILABLE") {
        summaryEl.innerHTML = `<p class="muted">Ready for resident reservation.</p>`;
      } else {
        const tags = [];
        if (box.perishable) tags.push(`<span class="tag tag-perishable">Perishable</span>`);
        tags.push(`<span class="tag">Photos: ${box.photo_count || 0}</span>`);
        if (box.unlock_session) {
          tags.push(`<span class="tag tag-session">Keypad ${escapeHtml(box.unlock_session)} Unlocked</span>`);
        }
        summaryEl.innerHTML = `
          <p><strong>Flat ${escapeHtml(box.flat_no || "--")}</strong> · ${
            box.status === "RESERVED" ? "Awaiting courier keypad drop-off" : "Parcel secured inside"
          }</p>
          <div class="meta-tags">${tags.join("")}</div>
        `;
      }

      const hardwareLabels = {
        1: { servo: "SG90 Servo (GP14)", door: "MC-38 Reed (GP16)", parcel: "TCRT5000 IR (GP26)" },
        2: { servo: "SG90 Servo (GP18)", door: "MC-38 Reed (GP19)", parcel: "TCRT5000 IR (GP27)" },
      }[bid];

      $(`box${bid}ServoLabel`).textContent = isAdmin ? hardwareLabels.servo : "Lock";
      $(`box${bid}DoorLabel`).textContent = isAdmin ? hardwareLabels.door : "Door";
      $(`box${bid}ParcelLabel`).textContent = isAdmin ? hardwareLabels.parcel : "Contents";

      const servoEl = $(`box${bid}Servo`);
      servoEl.textContent = isAdmin
        ? box.servo_angle === 90
          ? "90° · Unlocked"
          : "0° · Locked"
        : box.servo_angle === 90
          ? "Unlocked"
          : "Locked";
      servoEl.className = `tel-val ${box.servo_angle === 90 ? "ok" : ""}`;

      const doorEl = $(`box${bid}Door`);
      doorEl.textContent = box.door_open ? "Open" : "Closed";
      doorEl.className = `tel-val ${box.tamper_alert ? "alert" : box.door_open ? "ok" : ""}`;

      const adcVal = Number(box.adc_raw ?? 58000);
      const parcelEl = $(`box${bid}Parcel`);
      parcelEl.textContent = isAdmin
        ? `${box.parcel_present ? "PARCEL" : "Empty"} (${adcVal.toLocaleString()})`
        : box.parcel_present
          ? "Parcel inside"
          : "Empty";
      parcelEl.className = `tel-val ${box.parcel_present ? "ok" : ""}`;
      $(`box${bid}AdcWrap`).classList.toggle("hidden", !isAdmin);
      $(`box${bid}AdcBar`).style.width = `${Math.max(0, Math.min(100, (adcVal / 65535) * 100)).toFixed(1)}%`;

      const actionsEl = $(`box${bid}Actions`);
      const btns = [];
      if (box.status === "AVAILABLE") {
        btns.push(`<button class="btn btn-primary" data-reserve="${bid}" type="button">Reserve Box ${bid}</button>`);
      } else {
        const mine = myBookings.find(
          (b) => b.is_mine && b.box_id === bid && (b.status === "RESERVED" || b.status === "OCCUPIED")
        );
        const activeReserved = myBookings.find(
          (b) => b.box_id === bid && b.status === "RESERVED"
        );
        if (mine) {
          btns.push(`<button class="btn btn-secondary" data-view-mine="1" type="button">View My PINs & Photos</button>`);
        }
        if (box.status === "RESERVED" && (mine?.status === "RESERVED" || isAdmin)) {
          const targetId = mine?.booking_id || box.booking_id || activeReserved?.booking_id || "";
          btns.push(
            `<button class="btn btn-danger" data-cancel-box="${bid}" data-cancel-booking-id="${escapeHtml(
              targetId
            )}" type="button">Cancel Reservation</button>`
          );
        }
      }
      if (box.tamper_alert && isAdmin) {
        btns.push(`<button class="btn btn-danger" data-box-clear-tamper="${bid}" type="button">Clear Tamper</button>`);
      }
      actionsEl.innerHTML = btns.join("") || `<span class="small muted">Occupied by another unit</span>`;

      actionsEl.querySelectorAll("[data-reserve]").forEach((btn) => {
        btn.addEventListener("click", () => openReserveModal(Number(btn.getAttribute("data-reserve"))));
      });
      actionsEl.querySelectorAll("[data-view-mine]").forEach((btn) => {
        btn.addEventListener("click", () => switchTab("bookings"));
      });
      actionsEl.querySelectorAll("[data-cancel-box]").forEach((btn) => {
        btn.addEventListener("click", () =>
          handleCancelBooking(
            btn.getAttribute("data-cancel-booking-id") || null,
            Number(btn.getAttribute("data-cancel-box"))
          )
        );
      });
      actionsEl.querySelectorAll("[data-box-clear-tamper]").forEach((btn) => {
        btn.addEventListener("click", () => handleClearTamper(Number(btn.getAttribute("data-box-clear-tamper"))));
      });
    }
  }

  function renderMyBookings() {
    const list = $("myBookingsList");
    const bookings = (state.snapshot?.bookings || []).filter((b) => b.is_mine);
    if (bookings.length === 0) {
      list.innerHTML = `<div class="card"><p class="muted">No bookings found for your account yet. Reserve Box 1 or Box 2 from the Dashboard.</p></div>`;
      return;
    }

    list.innerHTML = bookings
      .map((b) => {
        const revealed = Boolean(state.revealPickupPin[b.booking_id]);
        const dropDisplay = b.drop_pin ? escapeHtml(b.drop_pin) : "WIPED";
        const pickupDisplay = b.pickup_pin ? (revealed ? escapeHtml(b.pickup_pin) : "••••••") : "WIPED";

        const photosHtml =
          b.photos && b.photos.length > 0
            ? `<div class="photo-gallery">${b.photos
                .map(
                  (p, idx) => `
                  <button class="photo-thumb" type="button" data-photo-booking="${escapeHtml(b.booking_id)}" data-photo-idx="${idx}">
                    <img src="${escapeHtml(p.url)}" alt="${escapeHtml(p.kind)} snapshot" />
                    <div class="photo-thumb-meta">
                      <strong>${escapeHtml(p.kind)}</strong><br />
                      <span class="muted">${formatTime(p.captured_at)}</span>
                    </div>
                  </button>`
                )
                .join("")}</div>`
            : `<p class="muted small">No ESP32-S3 snapshots yet.</p>`;

        return `
          <article class="card">
            <div class="box-card-header">
              <div>
                <span class="box-label">Box ${b.box_id} · ${escapeHtml(b.booking_id)}</span>
                <h3>Flat ${escapeHtml(b.flat_no)} ${b.perishable ? '<span class="tag tag-perishable">Perishable</span>' : ""}</h3>
              </div>
              <span class="status-badge status-${escapeHtml(b.status.toLowerCase())}">${escapeHtml(b.status)}</span>
            </div>

            <div class="pin-grid">
              <div class="pin-box">
                <span class="tel-label small">Courier Drop-Off PIN</span>
                <div class="pin-code">${dropDisplay}</div>
                <div class="form-actions">
                  ${
                    b.drop_pin
                      ? `<button class="btn btn-secondary btn-sm" data-copy-pin="${escapeHtml(b.drop_pin)}" type="button">Copy PIN</button>`
                      : `<span class="tag">${b.drop_pin_used ? "Used & Wiped" : "Wiped"}</span>`
                  }
                </div>
              </div>

              <div class="pin-box">
                <span class="tel-label small">Resident Pickup PIN</span>
                <div class="pin-code">${pickupDisplay}</div>
                <div class="form-actions">
                  ${
                    b.pickup_pin
                      ? `
                        <button class="btn btn-secondary btn-sm" data-toggle-pin="${escapeHtml(b.booking_id)}" type="button">${revealed ? "Hide" : "Reveal"}</button>
                        <button class="btn btn-secondary btn-sm" data-copy-pin="${escapeHtml(b.pickup_pin)}" type="button">Copy</button>
                      `
                      : `<span class="tag">Cleared</span>`
                  }
                </div>
              </div>
            </div>

            ${
              b.status === "RESERVED"
                ? `<button class="btn btn-danger btn-sm" data-cancel-booking="${escapeHtml(b.booking_id)}" type="button">Cancel Reservation</button>`
                : ""
            }

            <div>
              <strong>${state.user?.role === "admin" ? "ESP32-S3 Proof Gallery" : "Delivery & Pickup Photos"} (${b.photos?.length || 0})</strong>
              ${photosHtml}
            </div>
          </article>
        `;
      })
      .join("");

    list.querySelectorAll("[data-copy-pin]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pin = btn.getAttribute("data-copy-pin");
        try {
          await navigator.clipboard.writeText(pin);
          showToast(`Copied PIN ${pin}.`, "ok");
        } catch {
          showToast(`PIN: ${pin}`, "info");
        }
      });
    });

    list.querySelectorAll("[data-toggle-pin]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-toggle-pin");
        state.revealPickupPin[id] = !state.revealPickupPin[id];
        renderMyBookings();
      });
    });

    list.querySelectorAll("[data-cancel-booking]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-cancel-booking");
        const bk = bookings.find((b) => b.booking_id === id);
        handleCancelBooking(id, bk?.box_id || null);
      });
    });

    list.querySelectorAll("[data-photo-booking]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bid = btn.getAttribute("data-photo-booking");
        const idx = Number(btn.getAttribute("data-photo-idx"));
        const booking = bookings.find((b) => b.booking_id === bid);
        const photo = booking?.photos?.[idx];
        if (!photo) return;
        openPhotoModal(`Box ${booking.box_id} · ${photo.kind}`, photo.url, `${photo.captured_at} · ${photo.source}`);
      });
    });
  }

  function renderEvents() {
    const list = $("eventLogList");
    const events = state.snapshot?.events || [];
    const filtered = events.filter((ev) => {
      if (state.eventFilter === "alerts") return ev.severity === "critical" || ev.severity === "warning";
      if (state.eventFilter === "box1") return ev.box_id === 1;
      if (state.eventFilter === "box2") return ev.box_id === 2;
      return true;
    });

    if (filtered.length === 0) {
      list.innerHTML = `<div class="empty-log">No matching events yet.</div>`;
      return;
    }

    list.innerHTML = filtered
      .map(
        (ev) => `
        <div class="event-item sev-${escapeHtml(ev.severity || "info")}">
          <span class="event-badge">${escapeHtml(ev.type || "EVENT")}</span>
          <div>
            <div>
              <strong>${ev.box_id ? `Box ${ev.box_id}` : "Kiosk"}</strong>
              <span class="event-time">${formatTime(ev.ts)}</span>
            </div>
            <div>${escapeHtml(ev.message || "")}</div>
          </div>
        </div>
      `
      )
      .join("");
  }

  function renderAdminUsers() {
    if (state.user?.role !== "admin") return;
    const body = $("adminUsersBody");
    body.innerHTML = state.adminUsers
      .map(
        (u) => `
        <tr>
          <td><code>${escapeHtml(u.account_number)}</code></td>
          <td>${escapeHtml(u.flat_no)}</td>
          <td>${escapeHtml(u.username)}</td>
          <td>${escapeHtml(u.role)}</td>
          <td>${u.is_active ? "Active" : "Disabled"}${u.must_change_password ? " (Temp PW)" : ""}</td>
          <td>
            <div class="form-actions">
              ${
                u.id !== state.user.id
                  ? `<button class="btn btn-secondary btn-sm" data-toggle-user="${escapeHtml(u.id)}" type="button">${
                      u.is_active ? "Disable" : "Enable"
                    }</button>`
                  : ""
              }
              <button class="btn btn-secondary btn-sm" data-reset-user="${escapeHtml(u.id)}" data-reset-label="${escapeHtml(
          `${u.account_number} (${u.username})`
        )}" type="button">Reset PW</button>
            </div>
          </td>
        </tr>
      `
      )
      .join("");

    body.querySelectorAll("[data-toggle-user]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await apiFetch("/api/admin/user-action", {
            method: "PATCH",
            body: JSON.stringify({ user_id: btn.getAttribute("data-toggle-user"), action: "toggle_active" }),
          });
          showToast("Updated user status.", "ok");
          loadAdminUsers();
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });

    body.querySelectorAll("[data-reset-user]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("resetPwUserId").value = btn.getAttribute("data-reset-user");
        $("resetPwTargetLabel").textContent = `Account: ${btn.getAttribute("data-reset-label")}`;
        $("resetPwInput").value = "";
        $("resetPwModal").classList.remove("hidden");
      });
    });

    const bookingsBody = $("adminBookingsBody");
    if (bookingsBody) {
      const dbActive = (state.snapshot?.bookings || []).filter(
        (b) => b.status === "RESERVED" || b.status === "OCCUPIED"
      );
      const rows = dbActive.map((b) => ({
        box_id: b.box_id,
        booking_id: b.booking_id,
        flat_no: b.flat_no,
        account_number: b.account_number,
        status: b.status,
        synced: true,
      }));
      // Also surface any live kiosk RESERVED/OCCUPIED box missing from DB bookings
      const kioskBoxes = state.snapshot?.kiosk?.boxes || {};
      for (const bid of [1, 2]) {
        const kb = kioskBoxes[String(bid)];
        if (!kb || (kb.status !== "RESERVED" && kb.status !== "OCCUPIED")) continue;
        const alreadyListed = rows.some(
          (r) => (kb.booking_id && r.booking_id === kb.booking_id) || r.box_id === bid
        );
        if (!alreadyListed) {
          rows.push({
            box_id: bid,
            booking_id: kb.booking_id || "",
            flat_no: kb.flat_no || "--",
            account_number: "Unsynced (kiosk only)",
            status: kb.status,
            synced: false,
          });
        }
      }

      if (rows.length === 0) {
        bookingsBody.innerHTML = `<tr><td colspan="6" class="muted small">No active reservations or occupied boxes.</td></tr>`;
      } else {
        bookingsBody.innerHTML = rows
          .map(
            (r) => `
            <tr>
              <td>Box ${escapeHtml(r.box_id)}</td>
              <td><code>${escapeHtml(r.booking_id || "--")}</code></td>
              <td>${escapeHtml(r.flat_no || "--")}</td>
              <td>${escapeHtml(r.account_number || "--")}</td>
              <td><span class="status-badge status-${escapeHtml(r.status.toLowerCase())}">${escapeHtml(r.status)}</span></td>
              <td>
                ${
                  r.status === "RESERVED"
                    ? `<button class="btn btn-danger btn-sm" data-admin-cancel-box="${escapeHtml(
                        r.box_id
                      )}" data-admin-cancel-id="${escapeHtml(r.booking_id || "")}" type="button">Cancel</button>`
                    : `<span class="small muted">Awaiting pickup</span>`
                }
              </td>
            </tr>`
          )
          .join("");

        bookingsBody.querySelectorAll("[data-admin-cancel-box]").forEach((btn) => {
          btn.addEventListener("click", () =>
            handleCancelBooking(
              btn.getAttribute("data-admin-cancel-id") || null,
              Number(btn.getAttribute("data-admin-cancel-box"))
            )
          );
        });
      }
    }

    const mediaGrid = $("intruderMediaGrid");
    const intruder = state.snapshot?.intruder_media || [];
    if (intruder.length === 0) {
      mediaGrid.innerHTML = `<p class="muted small">No TAMPER or BAD_PIN snapshots recorded.</p>`;
    } else {
      mediaGrid.innerHTML = intruder
        .map(
          (m, idx) => `
          <button class="photo-thumb" type="button" data-intruder-idx="${idx}">
            <img src="${escapeHtml(m.url)}" alt="${escapeHtml(m.kind)} snapshot" />
            <div class="photo-thumb-meta">
              <strong>Box ${m.box_id} · ${escapeHtml(m.kind)}</strong><br />
              <span class="muted">${formatTime(m.captured_at)}</span>
            </div>
          </button>
        `
        )
        .join("");

      mediaGrid.querySelectorAll("[data-intruder-idx]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const m = intruder[Number(btn.getAttribute("data-intruder-idx"))];
          if (m) openPhotoModal(`Box ${m.box_id} · ${m.kind}`, m.url, `${m.captured_at} · ${m.source}`);
        });
      });
    }
  }

  function renderAll() {
    renderTopbar();
    renderAlerts();
    renderBoxes();
    renderMyBookings();
    renderEvents();
    if (state.user?.role === "admin") {
      renderAdminUsers();
    }
  }

  // ---------------------------------------------------------------------------
  // Actions & Modals
  // ---------------------------------------------------------------------------
  function openReserveModal(boxId) {
    $("reserveBoxId").value = String(boxId);
    $("reserveModalTitle").textContent = `Reserve Box ${boxId}`;
    $("reserveFlatLocked").value = state.user?.flat_no || "";
    $("reservePerishableInput").checked = false;
    $("reserveModal").classList.remove("hidden");
  }

  function openPhotoModal(title, url, meta) {
    $("photoModalTitle").textContent = title;
    $("photoModalImg").src = url;
    $("photoModalMeta").textContent = meta;
    $("photoModal").classList.remove("hidden");
  }

  async function handleCancelBooking(bookingId, boxId = null) {
    const label = boxId
      ? `Box ${boxId}${bookingId ? ` (${bookingId})` : ""}`
      : `reservation ${bookingId || ""}`;
    if (!window.confirm(`Cancel ${label} and release the box?`)) {
      return;
    }
    const payload = {};
    if (bookingId) payload.booking_id = bookingId;
    if (boxId === 1 || boxId === 2) payload.box_id = boxId;
    try {
      const res = await apiFetch("/api/kiosk/cancel", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      showToast(res.message || "Reservation cancelled.", "ok");
      await refreshSnapshot();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  async function handleClearTamper(boxId) {
    try {
      const res = await apiFetch("/api/admin/clear-tamper", {
        method: "POST",
        body: JSON.stringify({ box_id: boxId }),
      });
      showToast(res.message || "Tamper alert cleared.", "ok");
      await refreshSnapshot();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  // ---------------------------------------------------------------------------
  // Event Binding
  // ---------------------------------------------------------------------------
  function bindEvents() {
    $("themeToggleBtn").addEventListener("click", toggleTheme);
    $("goToAccountBtn").addEventListener("click", () => switchTab("account"));

    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });

    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => $(btn.getAttribute("data-close")).classList.add("hidden"));
    });

    document.querySelectorAll(".filter-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".filter-tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.eventFilter = tab.getAttribute("data-filter") || "all";
        renderEvents();
      });
    });

    $("loginForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("loginError").classList.add("hidden");
      $("loginSubmitBtn").disabled = true;
      try {
        const res = await apiFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({
            identifier: $("loginIdentifier").value.trim(),
            password: $("loginPassword").value,
          }),
        });
        onAuthenticated(res.user);
      } catch (err) {
        $("loginError").textContent = err.message;
        $("loginError").classList.remove("hidden");
      } finally {
        $("loginSubmitBtn").disabled = false;
      }
    });

    $("logoutBtn").addEventListener("click", async () => {
      try {
        await apiFetch("/api/auth/logout", { method: "POST" });
      } catch {
        // ignore
      }
      onLoggedOut();
    });

    $("reserveForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("reserveSubmitBtn").disabled = true;
      try {
        const res = await apiFetch("/api/kiosk/reserve", {
          method: "POST",
          body: JSON.stringify({
            box_id: Number($("reserveBoxId").value),
            perishable: $("reservePerishableInput").checked,
          }),
        });
        $("reserveModal").classList.add("hidden");
        showToast(res.message || "Box reserved.", "ok");
        await refreshSnapshot();
        switchTab("bookings");
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        $("reserveSubmitBtn").disabled = false;
      }
    });

    $("profileForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = { username: $("accUsername").value.trim() };
      const newPw = $("accNewPassword").value;
      const curPw = $("accCurrentPassword").value;
      if (newPw) {
        payload.current_password = curPw;
        payload.new_password = newPw;
      }
      $("profileSaveBtn").disabled = true;
      try {
        const res = await apiFetch("/api/account/profile", {
          method: "PATCH",
          body: JSON.stringify(payload),
        });
        state.user = res.user;
        $("accCurrentPassword").value = "";
        $("accNewPassword").value = "";
        renderUserHeader();
        showToast("Profile updated.", "ok");
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        $("profileSaveBtn").disabled = false;
      }
    });

    $("createResidentForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("createResidentBtn").disabled = true;
      try {
        await apiFetch("/api/admin/users", {
          method: "POST",
          body: JSON.stringify({
            account_number: $("newAccNumber").value.trim(),
            flat_no: $("newFlatNo").value.trim(),
            username: $("newUsername").value.trim(),
            password: $("newTempPassword").value,
            role: "resident",
          }),
        });
        $("createResidentForm").reset();
        showToast("Resident account provisioned.", "ok");
        await loadAdminUsers();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        $("createResidentBtn").disabled = false;
      }
    });

    $("refreshUsersBtn").addEventListener("click", loadAdminUsers);

    $("resetPwForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await apiFetch("/api/admin/user-action", {
          method: "PATCH",
          body: JSON.stringify({
            user_id: $("resetPwUserId").value,
            action: "reset_password",
            new_password: $("resetPwInput").value,
          }),
        });
        $("resetPwModal").classList.add("hidden");
        showToast("Password reset (user must change on next login).", "ok");
        await loadAdminUsers();
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    bindEvents();
    checkSession();
  });
})();
