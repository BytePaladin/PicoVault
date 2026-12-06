(() => {
  "use strict";

  const CONFIG_STORAGE_KEY = "smartlocker_broker_cfg_v7";
  const THEME_STORAGE_KEY = "smartlocker_theme_v7";
  const TCRT_THRESHOLD_U16 = 30000;
  const CMD_TIMEOUT_MS = 9000;
  const MAX_LOG_ITEMS = 100;

  // Unique per-tab client ID for private targeted responses on resp/<client_id>
  const CLIENT_ID = `web-${Math.random().toString(36).slice(2, 10)}-${Date.now().toString(36)}`;

  const state = {
    client: null,
    mqttConnected: false,
    lwtStatus: "unknown", // "online" | "offline" | "unknown"
    kioskState: null,     // Authoritative retained state from Pico W
    pendingCmds: new Map(),
    events: [],
    eventFilter: "all",
    dismissedEmptyDropAt: {},
    drawerAuth: null,     // { flat_no, passcode, bookings: [...] } held in memory for this session
    revealPickupPin: {},  // booking_id -> boolean
  };

  // ---------------------------------------------------------------------------
  // DOM Helpers
  // ---------------------------------------------------------------------------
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
    if (Number.isNaN(d.getTime())) return iso;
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

  // ---------------------------------------------------------------------------
  // Theme Management
  // ---------------------------------------------------------------------------
  function initTheme() {
    const saved = localStorage.getItem(THEME_STORAGE_KEY);
    const theme = saved || "dark";
    document.documentElement.setAttribute("data-theme", theme);
    $("themeToggleBtn").textContent = theme === "dark" ? "☀" : "🌙";
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme") || "dark";
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem(THEME_STORAGE_KEY, next);
    $("themeToggleBtn").textContent = next === "dark" ? "☀" : "🌙";
  }

  // ---------------------------------------------------------------------------
  // Broker Configuration
  // ---------------------------------------------------------------------------
  function getDefaultConfig() {
    const fileCfg = typeof window.KIOSK_CONFIG === "object" && window.KIOSK_CONFIG ? window.KIOSK_CONFIG : {};
    return {
      host: String(fileCfg.host || "").trim(),
      port: Number(fileCfg.port || 8084),
      path: String(fileCfg.path || "/mqtt").trim() || "/mqtt",
      username: String(fileCfg.username || "").trim(),
      password: String(fileCfg.password || ""),
      kioskId: String(fileCfg.kioskId || "kiosk-01").trim() || "kiosk-01",
    };
  }

  function loadBrokerConfig() {
    const defaults = getDefaultConfig();
    try {
      const raw = localStorage.getItem(CONFIG_STORAGE_KEY);
      if (!raw) return defaults;
      const parsed = JSON.parse(raw);
      return {
        host: String(parsed.host ?? defaults.host).trim(),
        port: Number(parsed.port ?? defaults.port),
        path: String(parsed.path ?? defaults.path).trim() || "/mqtt",
        username: String(parsed.username ?? defaults.username).trim(),
        password: String(parsed.password ?? defaults.password),
        kioskId: String(parsed.kioskId ?? defaults.kioskId).trim() || "kiosk-01",
      };
    } catch {
      return defaults;
    }
  }

  function saveBrokerConfig(cfg) {
    localStorage.setItem(CONFIG_STORAGE_KEY, JSON.stringify(cfg));
  }

  function isConfigComplete(cfg) {
    return Boolean(cfg.host && cfg.port && cfg.kioskId);
  }

  function populateSettingsForm(cfg) {
    $("cfgHost").value = cfg.host;
    $("cfgPort").value = cfg.port;
    $("cfgPath").value = cfg.path;
    $("cfgUsername").value = cfg.username;
    $("cfgPassword").value = cfg.password;
    $("cfgKioskId").value = cfg.kioskId;
  }

  // ---------------------------------------------------------------------------
  // MQTT Connection & Targeted resp/<client_id> Handling
  // ---------------------------------------------------------------------------
  function topicPrefix() {
    return `smartlocker/${loadBrokerConfig().kioskId}`;
  }

  function connectMqtt() {
    const cfg = loadBrokerConfig();
    $("kioskIdLabel").textContent = cfg.kioskId;

    if (!isConfigComplete(cfg)) {
      $("setupNotice").classList.remove("hidden");
      updateConnectionPills("unconfigured");
      return;
    }
    $("setupNotice").classList.add("hidden");

    if (typeof window.mqtt === "undefined") {
      showToast("mqtt.js failed to load from CDN.", "err");
      updateConnectionPills("error");
      return;
    }

    if (state.client) {
      try {
        state.client.end(true);
      } catch {
        // ignore
      }
      state.client = null;
    }

    state.mqttConnected = false;
    state.lwtStatus = "unknown";
    updateConnectionPills("connecting");

    const path = cfg.path.startsWith("/") ? cfg.path : `/${cfg.path}`;
    const url = `wss://${cfg.host}:${cfg.port}${path}`;
    const prefix = `smartlocker/${cfg.kioskId}`;

    const client = window.mqtt.connect(url, {
      clientId: CLIENT_ID,
      username: cfg.username || undefined,
      password: cfg.password || undefined,
      clean: true,
      reconnectPeriod: 4000,
      connectTimeout: 10000,
    });

    state.client = client;

    client.on("connect", () => {
      state.mqttConnected = true;
      updateConnectionPills("connected");
      const topics = [
        `${prefix}/status`,
        `${prefix}/state`,
        `${prefix}/events`,
        `${prefix}/media`,
        `${prefix}/resp/${CLIENT_ID}`,
      ];
      client.subscribe(topics, { qos: 1 }, (err) => {
        if (err) {
          showToast(`Subscription error: ${err.message}`, "err");
        }
      });
    });

    client.on("reconnect", () => {
      state.mqttConnected = false;
      updateConnectionPills("connecting");
    });

    client.on("close", () => {
      state.mqttConnected = false;
      updateConnectionPills("disconnected");
    });

    client.on("error", (err) => {
      state.mqttConnected = false;
      updateConnectionPills("error");
      showToast(`EMQX error: ${err?.message || "Connection failed"}`, "err");
    });

    client.on("message", (topic, payloadBuf) => {
      const raw = payloadBuf.toString();
      if (topic === `${prefix}/status`) {
        state.lwtStatus = raw.trim().toLowerCase() === "online" ? "online" : "offline";
        renderTopbar();
        return;
      }

      let data;
      try {
        data = JSON.parse(raw);
      } catch {
        return;
      }

      if (topic === `${prefix}/state`) {
        state.kioskState = data;
        syncDrawerWithAuthoritativeState();
        renderAll();
      } else if (topic === `${prefix}/resp/${CLIENT_ID}`) {
        handleTargetedResponse(data);
      } else if (topic === `${prefix}/events`) {
        pushEvent(data);
      } else if (topic === `${prefix}/media`) {
        handleLiveMedia(data);
      }
    });
  }

  function sendCommand(action, body = {}) {
    if (!state.client || !state.mqttConnected) {
      showToast("Not connected to EMQX broker.", "err");
      return Promise.reject(new Error("MQTT disconnected"));
    }

    const cmdId = `cmd-${Math.random().toString(36).slice(2, 9)}`;
    const payload = {
      cmd_id: cmdId,
      client_id: CLIENT_ID,
      action,
      ...body,
    };

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        state.pendingCmds.delete(cmdId);
        renderBoxes();
        const errMsg = `No response from Pico W for ${action} (check if simulator/device is online).`;
        showToast(errMsg, "err");
        reject(new Error(errMsg));
      }, CMD_TIMEOUT_MS);

      state.pendingCmds.set(cmdId, { action, resolve, reject, timer });
      renderBoxes();

      state.client.publish(`${topicPrefix()}/cmd`, JSON.stringify(payload), { qos: 1 }, (err) => {
        if (err) {
          clearTimeout(timer);
          state.pendingCmds.delete(cmdId);
          renderBoxes();
          showToast(`Publish failed: ${err.message}`, "err");
          reject(err);
        }
      });
    });
  }

  function handleTargetedResponse(resp) {
    const pending = state.pendingCmds.get(resp.cmd_id);
    if (pending) {
      clearTimeout(pending.timer);
      state.pendingCmds.delete(resp.cmd_id);
      renderBoxes();
    }

    if (resp.ok) {
      showToast(resp.message || `${resp.action} succeeded.`, "ok");
      if (pending) pending.resolve(resp);
    } else {
      showToast(resp.message || `${resp.action} rejected.`, "err");
      if (pending) pending.reject(new Error(resp.message || resp.code || "Command rejected"));
    }
  }

  // ---------------------------------------------------------------------------
  // Private Drawer State & Live Media Sync
  // ---------------------------------------------------------------------------
  function syncDrawerWithAuthoritativeState() {
    if (!state.drawerAuth || !state.kioskState?.boxes) return;
    const updatedBookings = [];
    for (const b of state.drawerAuth.bookings) {
      const pub = state.kioskState.boxes[String(b.box_id)];
      if (pub && pub.booking_id === b.booking_id && pub.status !== "AVAILABLE") {
        b.status = pub.status;
        if (pub.status === "OCCUPIED") {
          b.drop_pin = null;
          b.drop_pin_used = true;
        }
        updatedBookings.push(b);
      } else if (pub && pub.status === "AVAILABLE" && b.photos?.some((p) => p.kind === "PICKUP")) {
        // Keep completed booking visible in drawer during this session so resident sees PICKUP photo
        b.status = "PICKUP_COMPLETED";
        updatedBookings.push(b);
      }
    }
    state.drawerAuth.bookings = updatedBookings;
  }

  function handleLiveMedia(mediaMsg) {
    if (!state.drawerAuth) return;
    const match = state.drawerAuth.bookings.find(
      (b) =>
        (mediaMsg.booking_id && b.booking_id === mediaMsg.booking_id) ||
        (mediaMsg.flat_no && b.flat_no === mediaMsg.flat_no && b.box_id === mediaMsg.box_id)
    );
    if (!match) return;

    const exists = match.photos.some(
      (p) => p.url === mediaMsg.url && p.captured_at === mediaMsg.captured_at
    );
    if (!exists) {
      match.photos.push({
        kind: mediaMsg.kind,
        url: mediaMsg.url,
        captured_at: mediaMsg.captured_at,
        source: mediaMsg.source || "cloudinary",
      });
      if (mediaMsg.kind === "PICKUP") {
        match.status = "PICKUP_COMPLETED";
      }
      renderDrawer();
      showToast(`New ${mediaMsg.kind} photo added to Box ${mediaMsg.box_id} gallery.`, "ok");
    }
  }

  function pushEvent(ev) {
    state.events.unshift(ev);
    if (state.events.length > MAX_LOG_ITEMS) {
      state.events.length = MAX_LOG_ITEMS;
    }
    renderEventLog();
  }

  // ---------------------------------------------------------------------------
  // Renderers
  // ---------------------------------------------------------------------------
  function updateConnectionPills(status) {
    const el = $("mqttStatusPill");
    el.className = "pill";
    if (status === "connected") {
      el.classList.add("pill-ok");
      el.innerHTML = `<span class="dot"></span><span>MQTT: Connected</span>`;
    } else if (status === "connecting") {
      el.classList.add("pill-warn");
      el.innerHTML = `<span class="dot"></span><span>MQTT: Connecting…</span>`;
    } else if (status === "error") {
      el.classList.add("pill-danger");
      el.innerHTML = `<span class="dot"></span><span>MQTT: Error</span>`;
    } else {
      el.classList.add("pill-neutral");
      el.innerHTML = `<span class="dot"></span><span>MQTT: Disconnected</span>`;
    }
    renderTopbar();
  }

  function renderTopbar() {
    const lwtEl = $("lwtStatusPill");
    lwtEl.className = "pill";
    if (state.lwtStatus === "online") {
      lwtEl.classList.add("pill-ok");
      lwtEl.innerHTML = `<span class="dot"></span><span>Pico W: Online</span>`;
    } else if (state.lwtStatus === "offline") {
      lwtEl.classList.add("pill-danger");
      lwtEl.innerHTML = `<span class="dot"></span><span>Pico W: Offline (LWT)</span>`;
    } else {
      lwtEl.innerHTML = `<span class="dot"></span><span>Pico W: Unknown</span>`;
    }

    const tempEl = $("tempStatusPill");
    tempEl.className = "pill";
    const tel = state.kioskState?.telemetry;
    if (tel && typeof tel.temp_c === "number") {
      tempEl.textContent = `DS18B20: ${tel.temp_c.toFixed(1)} °C`;
      tempEl.classList.add(tel.overheat_alert ? "pill-danger" : "pill-ok");
    } else {
      tempEl.textContent = "DS18B20: --.- °C";
    }

    const count = state.drawerAuth?.bookings?.length || 0;
    const badge = $("drawerCountBadge");
    badge.textContent = String(count);
    badge.classList.toggle("hidden", count === 0);
  }

  function renderAlertBanners() {
    const container = $("alertBanners");
    const ks = state.kioskState;
    if (!ks) {
      container.innerHTML = "";
      return;
    }

    const banners = [];

    if (ks.telemetry?.overheat_alert) {
      banners.push(`
        <div class="alert-banner">
          <div>
            <div class="alert-banner-title">OVERHEAT ALERT · DS18B20 ${ks.telemetry.temp_c.toFixed(1)} °C (≥ 32.0 °C)</div>
            <div class="small">Internal kiosk enclosure exceeded safe threshold for perishable deliveries.</div>
          </div>
        </div>
      `);
    }

    if (ks.security?.keypad_locked) {
      banners.push(`
        <div class="alert-banner">
          <div>
            <div class="alert-banner-title">BAD_PIN_LOCKOUT · 4×4 Keypad Locked (${ks.security.keypad_lockout_remaining_s}s remaining)</div>
            <div class="small">3 consecutive wrong PINs detected. ESP32-S3 captured an intruder snapshot.</div>
          </div>
        </div>
      `);
    }

    for (const bid of ["1", "2"]) {
      const box = ks.boxes?.[bid];
      if (!box) continue;
      if (box.tamper_alert) {
        banners.push(`
          <div class="alert-banner">
            <div>
              <div class="alert-banner-title">FORCED_OPEN_TAMPER · Box ${bid}</div>
              <div class="small">MC-38 reed switch opened while SG90 was locked (0°). Intruder snapshot captured.</div>
            </div>
            <button class="btn btn-danger btn-sm" data-clear-tamper="${bid}" type="button">Clear Tamper</button>
          </div>
        `);
      }

      if (box.last_empty_drop_at && state.dismissedEmptyDropAt[bid] !== box.last_empty_drop_at) {
        banners.push(`
          <div class="alert-banner warning">
            <div>
              <div class="alert-banner-title">EMPTY_DROP_REJECTED · Box ${bid}</div>
              <div class="small">Door closed with TCRT5000 ADC=${box.adc_raw.toLocaleString()} (&gt; 30,000 empty). Reservation kept active.</div>
            </div>
            <button class="btn btn-secondary btn-sm" data-dismiss-empty="${bid}" type="button">Dismiss</button>
          </div>
        `);
      }
    }

    container.innerHTML = banners.join("");

    container.querySelectorAll("[data-clear-tamper]").forEach((btn) => {
      btn.addEventListener("click", () => {
        sendCommand("CLEAR_ALERT", { box_id: Number(btn.getAttribute("data-clear-tamper")) }).catch(() => {});
      });
    });

    container.querySelectorAll("[data-dismiss-empty]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bid = btn.getAttribute("data-dismiss-empty");
        state.dismissedEmptyDropAt[bid] = ks.boxes[bid].last_empty_drop_at;
        renderAlertBanners();
      });
    });
  }

  function renderBoxes() {
    const ks = state.kioskState;
    const isBusy = state.pendingCmds.size > 0;

    for (const bid of [1, 2]) {
      const box = ks?.boxes?.[String(bid)] || {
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

      const card = $(`boxCard${bid}`);
      card.classList.toggle("tampered", Boolean(box.tamper_alert));

      const statusEl = $(`box${bid}Status`);
      statusEl.textContent = box.status;
      statusEl.className = `status-badge status-${box.status.toLowerCase()}`;

      // Public redacted booking summary (no PINs or photo URLs)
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

      // Telemetry
      const servoEl = $(`box${bid}Servo`);
      servoEl.textContent = box.servo_angle === 90 ? "90° · Unlocked" : "0° · Locked";
      servoEl.className = `tel-val ${box.servo_angle === 90 ? "ok" : ""}`;

      const doorEl = $(`box${bid}Door`);
      doorEl.textContent = box.door_open ? "OPEN" : "Closed";
      doorEl.className = `tel-val ${box.tamper_alert ? "alert" : box.door_open ? "ok" : ""}`;

      const parcelEl = $(`box${bid}Parcel`);
      const adcVal = Number(box.adc_raw ?? 58000);
      parcelEl.textContent = `${box.parcel_present ? "PARCEL" : "Empty"} (${adcVal.toLocaleString()})`;
      parcelEl.className = `tel-val ${box.parcel_present ? "ok" : ""}`;

      const pct = Math.max(0, Math.min(100, (adcVal / 65535) * 100));
      $(`box${bid}AdcBar`).style.width = `${pct.toFixed(1)}%`;

      // Actions
      const actionsEl = $(`box${bid}Actions`);
      const buttons = [];
      if (box.status === "AVAILABLE") {
        buttons.push(
          `<button class="btn btn-primary" data-reserve="${bid}" ${isBusy || !state.mqttConnected ? "disabled" : ""} type="button">Reserve Box ${bid}</button>`
        );
      } else {
        buttons.push(
          `<button class="btn btn-secondary" data-open-drawer-flat="${escapeHtml(box.flat_no || "")}" type="button">Access My Booking</button>`
        );
      }
      if (box.tamper_alert) {
        buttons.push(
          `<button class="btn btn-danger" data-box-clear-tamper="${bid}" ${isBusy ? "disabled" : ""} type="button">Clear Tamper</button>`
        );
      }
      actionsEl.innerHTML = buttons.join("");

      actionsEl.querySelectorAll("[data-reserve]").forEach((btn) => {
        btn.addEventListener("click", () => openReserveModal(Number(btn.getAttribute("data-reserve"))));
      });
      actionsEl.querySelectorAll("[data-open-drawer-flat]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const flat = btn.getAttribute("data-open-drawer-flat");
          if (flat && !$("authFlatInput").value) {
            $("authFlatInput").value = flat;
          }
          openDrawer();
        });
      });
      actionsEl.querySelectorAll("[data-box-clear-tamper]").forEach((btn) => {
        btn.addEventListener("click", () => {
          sendCommand("CLEAR_ALERT", { box_id: Number(btn.getAttribute("data-box-clear-tamper")) }).catch(() => {});
        });
      });
    }
  }

  function renderDrawer() {
    const content = $("drawerContent");
    const signOutBtn = $("lockDrawerBtn");

    if (!state.drawerAuth || state.drawerAuth.bookings.length === 0) {
      signOutBtn.classList.add("hidden");
      content.innerHTML = `
        <div class="empty-drawer">
          Authenticate above with your Flat # and 4-digit passcode (or reserve a box) to view your 6-digit keypad PINs and Cloudinary photo gallery.
        </div>
      `;
      renderTopbar();
      return;
    }

    signOutBtn.classList.remove("hidden");
    content.innerHTML = state.drawerAuth.bookings
      .map((b) => {
        const revealed = Boolean(state.revealPickupPin[b.booking_id]);
        const pickupDisplay = revealed ? escapeHtml(b.pickup_pin) : "••••••";
        const dropDisplay = b.drop_pin_used || !b.drop_pin ? "WIPED" : escapeHtml(b.drop_pin);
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
            : `<p class="muted small">No ESP32-S3 snapshots captured yet for this booking.</p>`;

        return `
          <div class="drawer-booking-card">
            <div class="box-card-header">
              <div>
                <span class="box-label">Box ${b.box_id} · ${escapeHtml(b.booking_id)}</span>
                <h3>Flat ${escapeHtml(b.flat_no)}</h3>
              </div>
              <span class="status-badge status-${b.status === "RESERVED" ? "reserved" : b.status === "OCCUPIED" ? "occupied" : "available"}">${escapeHtml(b.status)}</span>
            </div>

            <div class="pin-grid">
              <div class="pin-box">
                <span class="tel-label small">Courier Drop-Off PIN</span>
                <div class="pin-code">${dropDisplay}</div>
                <div class="form-actions">
                  ${
                    b.drop_pin_used || !b.drop_pin
                      ? `<span class="tag">Used &amp; Wiped</span>`
                      : `<button class="btn btn-secondary btn-sm" data-copy-pin="${escapeHtml(b.drop_pin)}" type="button">Copy PIN</button>`
                  }
                </div>
              </div>

              <div class="pin-box">
                <span class="tel-label small">Resident Pickup PIN</span>
                <div class="pin-code">${pickupDisplay}</div>
                <div class="form-actions">
                  <button class="btn btn-secondary btn-sm" data-toggle-pin="${escapeHtml(b.booking_id)}" type="button">
                    ${revealed ? "Hide" : "Reveal"}
                  </button>
                  <button class="btn btn-secondary btn-sm" data-copy-pin="${escapeHtml(b.pickup_pin)}" type="button">Copy</button>
                </div>
              </div>
            </div>

            <p class="muted small">Enter the 6-digit PIN on the kiosk's physical 4×4 keypad to unlock the door.</p>

            ${
              b.status === "RESERVED"
                ? `<button class="btn btn-danger btn-sm" data-cancel-box="${b.box_id}" type="button">Cancel Reservation</button>`
                : ""
            }

            <div>
              <strong>ESP32-S3 Photo Log (${b.photos?.length || 0})</strong>
              ${photosHtml}
            </div>
          </div>
        `;
      })
      .join("");

    content.querySelectorAll("[data-copy-pin]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pin = btn.getAttribute("data-copy-pin");
        try {
          await navigator.clipboard.writeText(pin);
          showToast(`Copied PIN ${pin} to clipboard.`, "ok");
        } catch {
          showToast(`PIN: ${pin}`, "info");
        }
      });
    });

    content.querySelectorAll("[data-toggle-pin]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const id = btn.getAttribute("data-toggle-pin");
        state.revealPickupPin[id] = !state.revealPickupPin[id];
        renderDrawer();
      });
    });

    content.querySelectorAll("[data-cancel-box]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const boxId = Number(btn.getAttribute("data-cancel-box"));
        try {
          await sendCommand("CANCEL_RESERVE", {
            box_id: boxId,
            flat_no: state.drawerAuth.flat_no,
            passcode: state.drawerAuth.passcode,
          });
          state.drawerAuth.bookings = state.drawerAuth.bookings.filter((b) => b.box_id !== boxId);
          renderDrawer();
        } catch {
          // toast already displayed
        }
      });
    });

    content.querySelectorAll("[data-photo-booking]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bid = btn.getAttribute("data-photo-booking");
        const idx = Number(btn.getAttribute("data-photo-idx"));
        const booking = state.drawerAuth.bookings.find((b) => b.booking_id === bid);
        const photo = booking?.photos?.[idx];
        if (!photo) return;
        $("photoModalTitle").textContent = `Box ${booking.box_id} · ${photo.kind}`;
        $("photoModalImg").src = photo.url;
        $("photoModalMeta").textContent = `Captured: ${photo.captured_at} · Source: ${photo.source || "cloudinary"}`;
        $("photoModal").classList.remove("hidden");
      });
    });

    renderTopbar();
  }

  function renderEventLog() {
    const list = $("eventLogList");
    const filtered = state.events.filter((ev) => {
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

  function renderAll() {
    renderTopbar();
    renderAlertBanners();
    renderBoxes();
    renderDrawer();
    renderEventLog();
  }

  // ---------------------------------------------------------------------------
  // Modals & Drawer Controls
  // ---------------------------------------------------------------------------
  function openDrawer() {
    $("drawerBackdrop").classList.remove("hidden");
    $("privateDrawer").classList.remove("hidden");
  }

  function closeDrawer() {
    $("drawerBackdrop").classList.add("hidden");
    $("privateDrawer").classList.add("hidden");
  }

  function openReserveModal(boxId) {
    $("reserveBoxId").value = String(boxId);
    $("reserveModalTitle").textContent = `Reserve Box ${boxId}`;
    $("reserveFlatInput").value = state.drawerAuth?.flat_no || "";
    $("reservePasscodeInput").value = "";
    $("reservePerishableInput").checked = false;
    $("reserveModal").classList.remove("hidden");
    $("reserveFlatInput").focus();
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  // ---------------------------------------------------------------------------
  // Event Listeners & Boot
  // ---------------------------------------------------------------------------
  function bindEvents() {
    $("themeToggleBtn").addEventListener("click", toggleTheme);
    $("openDrawerBtn").addEventListener("click", openDrawer);
    $("closeDrawerBtn").addEventListener("click", closeDrawer);
    $("drawerBackdrop").addEventListener("click", closeDrawer);

    $("openSettingsBtn").addEventListener("click", () => {
      populateSettingsForm(loadBrokerConfig());
      $("settingsModal").classList.remove("hidden");
    });
    $("setupConfigureBtn").addEventListener("click", () => {
      populateSettingsForm(loadBrokerConfig());
      $("settingsModal").classList.remove("hidden");
    });

    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.getAttribute("data-close")));
    });

    $("reserveForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const boxId = Number($("reserveBoxId").value);
      const flatNo = $("reserveFlatInput").value.trim().toUpperCase();
      const passcode = $("reservePasscodeInput").value.trim();
      const perishable = $("reservePerishableInput").checked;

      if (!/^\d{4}$/.test(passcode)) {
        showToast("Passcode must be exactly 4 digits.", "err");
        return;
      }

      $("reserveSubmitBtn").disabled = true;
      try {
        const resp = await sendCommand("RESERVE", {
          box_id: boxId,
          flat_no: flatNo,
          passcode,
          perishable,
        });
        closeModal("reserveModal");
        if (resp.booking) {
          const prev = state.drawerAuth && state.drawerAuth.flat_no === flatNo && state.drawerAuth.passcode === passcode
            ? state.drawerAuth.bookings
            : [];
          state.drawerAuth = {
            flat_no: flatNo,
            passcode,
            bookings: [...prev.filter((b) => b.box_id !== resp.booking.box_id), resp.booking],
          };
          $("authFlatInput").value = flatNo;
          $("authPasscodeInput").value = passcode;
          renderDrawer();
          openDrawer();
        }
      } catch {
        // toast already shown
      } finally {
        $("reserveSubmitBtn").disabled = false;
      }
    });

    $("authDrawerForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const flatNo = $("authFlatInput").value.trim().toUpperCase();
      const passcode = $("authPasscodeInput").value.trim();
      if (!/^\d{4}$/.test(passcode)) {
        showToast("Enter a 4-digit passcode.", "err");
        return;
      }

      $("authSubmitBtn").disabled = true;
      try {
        const resp = await sendCommand("AUTH_DRAWER", { flat_no: flatNo, passcode });
        const bookings = Array.isArray(resp.bookings)
          ? resp.bookings
          : resp.booking
          ? [resp.booking]
          : [];
        state.drawerAuth = { flat_no: flatNo, passcode, bookings };
        renderDrawer();
      } catch {
        // toast already shown
      } finally {
        $("authSubmitBtn").disabled = false;
      }
    });

    $("lockDrawerBtn").addEventListener("click", () => {
      state.drawerAuth = null;
      state.revealPickupPin = {};
      $("authPasscodeInput").value = "";
      renderDrawer();
      showToast("Signed out of Private Drawer.", "info");
    });

    $("settingsForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const cfg = {
        host: $("cfgHost").value.trim(),
        port: Number($("cfgPort").value || 8084),
        path: $("cfgPath").value.trim() || "/mqtt",
        username: $("cfgUsername").value.trim(),
        password: $("cfgPassword").value,
        kioskId: $("cfgKioskId").value.trim() || "kiosk-01",
      };
      saveBrokerConfig(cfg);
      closeModal("settingsModal");
      connectMqtt();
    });

    $("resetSettingsBtn").addEventListener("click", () => {
      localStorage.removeItem(CONFIG_STORAGE_KEY);
      populateSettingsForm(getDefaultConfig());
      showToast("Reset to config.js defaults.", "info");
    });

    document.querySelectorAll(".filter-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".filter-tab").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        state.eventFilter = tab.getAttribute("data-filter") || "all";
        renderEventLog();
      });
    });

    $("clearLogBtn").addEventListener("click", () => {
      state.events = [];
      renderEventLog();
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    bindEvents();
    renderAll();
    connectMqtt();
  });
})();
