/* SmartScanner Frontend Controller (Vanilla JS, English only) */

(function () {
  "use strict";

  const user = window.SMARTSCANNER_USER || { role: "user", username: "" };
  const state = {
    streamActive: false,
    images: [],
    selectedIds: new Set(),
    confirmCallback: null,
    latestUpdateRef: "",
    sidebarOpen: window.innerWidth > 900,
    lastStatusOk: true,
    failedPolls: 0,
    pollTimer: null,
    pendingCapture: false,
    camera: null,
    sawOffline: false,
    power: null, // null | "shutdown" | "reboot"
    lowBatteryToastShown: false,
    videos: [],
    sideTab: "photos",
    currentVideoId: null,
    recBusy: false,
    mode: "scanner",
  };

  const prefs = { fit: "auto", guide: "portrait" }; // fit: auto | fill | fit; guide: portrait | landscape | off
  const PREF_KEY = "smartscanner.prefs";

  const $ = (id) => document.getElementById(id);

  function esc(v) {
    return String(v === null || v === undefined ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function loadPrefs() {
    try {
      const raw = localStorage.getItem(PREF_KEY);
      if (raw) {
        const p = JSON.parse(raw);
        if (["auto", "fill", "fit"].includes(p.fit)) prefs.fit = p.fit;
        if (["portrait", "landscape", "off"].includes(p.guide)) prefs.guide = p.guide;
      }
    } catch (_) {}
  }

  function savePrefs() {
    try {
      localStorage.setItem(PREF_KEY, JSON.stringify(prefs));
    } catch (_) {}
  }

  function showToast(msg, kind = "ok", ms = 3600) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast " + kind;
    el.classList.remove("hidden");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " KB";
    return (bytes / (1024 * 1024)).toFixed(2) + " MB";
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined) return "--";
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return h > 0 ? `${h}h ${m}m` : `${m}m`;
  }

  function formatMinutes(min) {
    if (min === null || min === undefined) return "--";
    const h = Math.floor(min / 60);
    const m = min % 60;
    return h > 0 ? `${h}h ${m}m` : `${m}m`;
  }

  function formatTime(iso, synced) {
    if (!iso) return "--";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const str = d.toLocaleString("en-GB", {
      month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit"
    });
    return synced === false ? str + " (clock not synced)" : str;
  }

  async function api(url, opts = {}) {
    const cfg = Object.assign({ headers: {} }, opts);
    if (cfg.body && typeof cfg.body === "object") {
      cfg.headers["Content-Type"] = "application/json";
      cfg.body = JSON.stringify(cfg.body);
    }
    const res = await fetch(url, cfg);
    if (res.status === 401) {
      window.location.href = "/login";
      throw new Error("Unauthorized");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function openModal(id) {
    $(id).classList.remove("hidden");
  }

  function closeModal(id) {
    $(id).classList.add("hidden");
  }

  function isOpen(id) {
    return !$(id).classList.contains("hidden");
  }

  function askConfirm(title, message, onConfirm) {
    $("confirmTitle").textContent = title;
    $("confirmMessage").textContent = message;
    state.confirmCallback = onConfirm;
    openModal("confirmModal");
  }

  function thumbUrl(img) {
    return `/api/images/${img.id}/thumb?v=${img.rev || 0}`;
  }

  function fileUrl(img) {
    return `/api/images/${img.id}/file?v=${img.rev || 0}`;
  }

  // ---- Sidebar visibility ----
  function syncSidebar() {
    const ws = document.querySelector(".workspace");
    ws.classList.toggle("sidebar-closed", !state.sidebarOpen);
    applyFit();
  }

  // ---- Fill / Fit and A4 guide ----
  function effectiveFill() {
    if (prefs.fit === "fill") return true;
    if (prefs.fit === "fit") return false;
    return !!document.fullscreenElement || !state.sidebarOpen;
  }

  function applyFit() {
    const fill = effectiveFill();
    const wrap = $("playerWrap");
    wrap.classList.toggle("fill", fill);
    $("fitToggleBtn").textContent = fill ? "Fill" : "Fit";
    const chip = $("fillChip");
    const showChip = fill && state.streamActive;
    chip.classList.toggle("hidden", !showChip);
    chip.textContent = "Fill view: edges are cropped here, the capture contains the full frame";
    updateGuide();
  }

  function updateGuide() {
    const guide = $("a4Guide");
    const btn = $("guideBtn");
    btn.textContent = "Guide: " + (prefs.guide === "off" ? "Off" : prefs.guide === "portrait" ? "Portrait" : "Landscape");
    if (prefs.guide === "off" || !state.streamActive) {
      guide.classList.add("hidden");
      return;
    }
    const wrap = $("playerWrap");
    const img = $("liveStream");
    const cw = wrap.clientWidth;
    const ch = wrap.clientHeight;
    if (!cw || !ch) return;
    const cam = state.camera || {};
    let iw = img.naturalWidth;
    let ih = img.naturalHeight;
    if (!iw || !ih) {
      const rot = (cam.rotation || 0) % 180 !== 0;
      iw = (cam.preview_size && cam.preview_size[0]) || 4;
      ih = (cam.preview_size && cam.preview_size[1]) || 3;
      if (rot) { const t = iw; iw = ih; ih = t; }
    }
    const fill = effectiveFill();
    const scale = fill ? Math.max(cw / iw, ch / ih) : Math.min(cw / iw, ch / ih);
    const dw = iw * scale;
    const dh = ih * scale;
    const ox = (cw - dw) / 2;
    const oy = (ch - dh) / 2;
    // Visible part of the frame; the guide always fits inside it so anything within the guide is captured.
    const x0 = Math.max(0, ox);
    const y0 = Math.max(0, oy);
    const x1 = Math.min(cw, ox + dw);
    const y1 = Math.min(ch, oy + dh);
    const availW = (x1 - x0) * 0.92;
    const availH = (y1 - y0) * 0.92;
    const ratio = prefs.guide === "portrait" ? 210 / 297 : 297 / 210; // width / height
    const gw = Math.min(availW, availH * ratio);
    const gh = gw / ratio;
    guide.style.width = gw + "px";
    guide.style.height = gh + "px";
    guide.style.left = (x0 + (x1 - x0 - gw) / 2) + "px";
    guide.style.top = (y0 + (y1 - y0 - gh) / 2) + "px";
    $("a4GuideLabel").textContent = "A4 - fit the whole page inside (25-40 cm)";
    guide.classList.remove("hidden");
  }

  // ---- Device mode (Scanner / Camera) and recording ----
  function applyMode(cam) {
    const mode = cam.device_mode === "camera" ? "camera" : "scanner";
    state.mode = mode;
    document.body.classList.toggle("mode-camera", mode === "camera");
    document.body.classList.toggle("mode-scanner", mode === "scanner");
    $("modeScannerBtn").classList.toggle("active", mode === "scanner");
    $("modeCameraBtn").classList.toggle("active", mode === "camera");
    const rec = !!cam.recording;
    $("modeScannerBtn").disabled = rec;
    $("modeCameraBtn").disabled = rec;
    if (document.activeElement !== $("cameraResSelect") && cam.camera_resolution) {
      $("cameraResSelect").value = cam.camera_resolution;
    }
    if (document.activeElement !== $("snapQualitySelect") && cam.camera_snap_quality) {
      $("snapQualitySelect").value = cam.camera_snap_quality;
    }
    if (mode === "scanner" && document.activeElement !== $("captureQualitySelect") && cam.scanner_resolution) {
      $("captureQualitySelect").value = cam.scanner_resolution;
    }
    $("cameraResSelect").disabled = rec;
    $("captureQualitySelect").disabled = rec;
    $("liveStream").title = cam.preview_size
      ? `Live view ${cam.preview_size[0]}x${cam.preview_size[1]} @ ${cam.fps || 0} fps`
      : "";
  }

  function pad2(n) { return String(n).padStart(2, "0"); }

  function renderRecording(cam) {
    const rec = cam.recording;
    const chip = $("recChip");
    chip.classList.toggle("hidden", !rec);
    ["recordBtn", "playerRecordBtn"].forEach((id) => {
      const b = $(id);
      b.classList.toggle("recording", !!rec);
      b.querySelector("span").textContent = rec ? "Stop" : (id === "recordBtn" ? "Record" : "Rec");
    });
    if (rec) {
      const t = Math.floor(rec.seconds || 0);
      $("recTime").textContent = `${pad2(Math.floor(t / 60))}:${pad2(t % 60)}`;
    }
    state.recording = !!rec;
  }

  async function toggleRecording() {
    if (state.recBusy) return;
    state.recBusy = true;
    try {
      if (state.recording) {
        const res = await api("/api/record/stop", { method: "POST" });
        renderStreamState(res.camera);
        showToast(res.video ? `Saved ${res.video.display_name}.` : "Recording stopped.");
        loadVideos();
        if (res.disk) renderStorage(res.disk);
      } else {
        const res = await api("/api/record/start", { method: "POST" });
        renderStreamState(res.camera);
        showToast(`Recording ${res.recording.name}...`, "ok", 2500);
      }
    } catch (err) {
      showToast(err.message, "err", 6000);
    } finally {
      state.recBusy = false;
      refreshStatus();
    }
  }

  async function setMode(mode) {
    if (mode === state.mode) return;
    try {
      const res = await api("/api/mode", { method: "POST", body: { mode } });
      state.streamActive = false; // reconnect the stream for the new frame size
      renderStreamState(res.camera);
      showToast(mode === "camera"
        ? "Camera mode: 720p/1080p view, photos 5-8MP, manual recording."
        : "Scanner mode: live view and capture share one resolution.");
    } catch (err) {
      showToast(err.message, "err", 5000);
    }
  }

  async function doSnapshot() {
    const btn = $("snapshotBtn");
    if (state.pendingCapture) return;
    btn.disabled = true;
    $("captureOverlay").classList.remove("hidden");
    $("captureOverlayText").textContent = "Taking photo...";
    state.pendingCapture = true;
    try {
      const res = await api("/api/snapshot", { method: "POST", body: { quality: $("snapQualitySelect").value } });
      state.pendingCapture = false;
      state.images.unshift(res.image);
      renderGallery();
      showToast(`Saved ${res.image.display_name}.`);
      setSideTab("photos");
    } catch (err) {
      state.pendingCapture = false;
      showToast(err.message, "err", 6000);
    } finally {
      state.pendingCapture = false;
      $("captureOverlay").classList.add("hidden");
      $("captureOverlayText").textContent = "Focusing and capturing - hold the camera steady...";
      btn.disabled = false;
      refreshStatus();
    }
  }

  // ---- Videos tab ----
  function setSideTab(tab) {
    state.sideTab = tab;
    const photos = tab === "photos";
    $("sideTabPhotos").classList.toggle("active", photos);
    $("sideTabVideos").classList.toggle("active", !photos);
    $("galleryList").classList.toggle("hidden", !photos);
    $("videoList").classList.toggle("hidden", photos);
    $("selectAllBtn").classList.toggle("hidden", !photos);
    if (!photos) $("deleteSelectedBtn").classList.add("hidden");
    else updateSelectionUI();
    if (!photos) loadVideos();
  }

  async function loadVideos() {
    try {
      const data = await api("/api/videos");
      state.videos = data.videos || [];
      renderStorage(data.disk);
      renderVideos();
    } catch (_) {}
  }

  function makeVideoCard(v) {
    const card = document.createElement("div");
    card.className = "scan-card";
    card.style.gridTemplateColumns = "88px 1fr auto";
    const thumb = document.createElement("img");
    thumb.className = "scan-thumb";
    thumb.src = `/api/videos/${v.id}/thumb`;
    thumb.alt = v.display_name;
    thumb.onerror = () => { thumb.style.visibility = "hidden"; };
    const info = document.createElement("div");
    info.className = "scan-info";
    const tag = v.status === "ready" ? "" :
      `<span class="scan-tag bad">${esc(v.status === "recording" ? "Recording" : v.status)}</span>`;
    const secs = Math.round(v.duration_sec || 0);
    info.innerHTML = `
      <div class="scan-name">${esc(v.display_name)}</div>
      <div class="scan-meta">${v.width}x${v.height} &bull; ${pad2(Math.floor(secs / 60))}:${pad2(secs % 60)} &bull; ${formatBytes(v.size_bytes)}</div>
      <div class="scan-meta">${esc(formatTime(v.recorded_at, v.time_synced))} &bull; ${esc(v.source_mode)}</div>
      <div>${tag}</div>`;
    const actions = document.createElement("div");
    actions.className = "scan-card-actions";
    const dl = document.createElement("a");
    dl.href = `/api/videos/${v.id}/download`;
    dl.className = "btn btn-sm btn-ghost";
    dl.textContent = "DL";
    dl.addEventListener("click", (e) => e.stopPropagation());
    const del = document.createElement("button");
    del.className = "btn btn-sm btn-ghost";
    del.textContent = "X";
    del.addEventListener("click", (e) => {
      e.stopPropagation();
      askConfirm("Delete Video", `Delete ${v.display_name}?`, () => deleteVideo(v.id));
    });
    actions.append(dl, del);
    card.addEventListener("click", () => openVideo(v.id));
    card.append(thumb, info, actions);
    return card;
  }

  function renderVideos() {
    const list = $("videoList");
    $("videoCount").textContent = String(state.videos.length);
    list.innerHTML = "";
    if (!state.videos.length) {
      list.innerHTML = '<div class="empty-state">No videos yet. Press Record to start.</div>';
      return;
    }
    const frag = document.createDocumentFragment();
    for (const v of state.videos) frag.appendChild(makeVideoCard(v));
    list.appendChild(frag);
  }

  async function deleteVideo(id) {
    try {
      await api("/api/videos/delete", { method: "POST", body: { ids: [id] } });
      if (state.currentVideoId === id) closeVideo();
      showToast("Video deleted.");
      loadVideos();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  function openVideo(id) {
    const v = state.videos.find((x) => x.id === id);
    if (!v) return;
    if (v.status !== "ready") {
      showToast("This recording is not playable (" + v.status + ").", "warn");
      return;
    }
    state.currentVideoId = id;
    $("videoTitle").textContent = v.display_name;
    $("videoDownloadBtn").href = `/api/videos/${id}/download`;
    $("videoMeta").textContent = `${v.width}x${v.height} | ${Math.round(v.duration_sec)} s | ${formatBytes(v.size_bytes)}`;
    const player = $("videoPlayer");
    player.src = `/api/videos/${id}/file`;
    openModal("videoModal");
  }

  function closeVideo() {
    const player = $("videoPlayer");
    player.pause();
    player.removeAttribute("src");
    player.load();
    state.currentVideoId = null;
    closeModal("videoModal");
  }

  // ---- Stream rendering ----
  function renderStreamState(cam) {
    const img = $("liveStream");
    const overlay = $("streamOverlay");
    const title = $("overlayTitle");
    const sub = $("overlaySub");
    const btn = $("streamToggleBtn");
    const badge = $("sleepBadge");

    state.camera = cam;
    $("rotLabel").textContent = cam.rotation;
    applyMode(cam);
    renderRecording(cam);

    // Motion Wake switch mirrors the server state (unless the user is touching it)
    const mw = $("motionWakeChk");
    if (document.activeElement !== mw) mw.checked = !!cam.motion_wake_enabled;
    $("motionWakeState").textContent = cam.motion_wake_enabled ? "On" : "Off";
    const lvl = $("motionLevelSelect");
    lvl.classList.toggle("hidden", !cam.motion_wake_enabled);
    if (document.activeElement !== lvl && cam.motion_level) lvl.value = cam.motion_level;

    const isActive = cam.state === "active";
    if (isActive) {
      badge.textContent = cam.thermal_throttled ? "Live (thermal limit)" : "Live";
      badge.className = cam.thermal_throttled ? "pill pill-warn" : "pill pill-active";
      btn.textContent = "Stop Stream";
      overlay.classList.add("hidden");
      if (!state.streamActive) {
        img.src = "/stream.mjpg?t=" + Date.now();
        img.classList.remove("hidden");
        state.streamActive = true;
      }
    } else {
      state.streamActive = false;
      img.classList.add("hidden");
      img.removeAttribute("src");
      btn.textContent = "Start Stream";
      overlay.classList.remove("hidden");
      if (cam.state === "motion_standby") {
        badge.textContent = "Standby (motion on)";
        badge.className = "pill pill-warn";
        title.textContent = "Standby - waiting for motion";
        sub.textContent = "The camera checks tiny low-res frames (1-2 fps) and starts the stream when it sees movement. Switch Motion Wake off for a full stop.";
      } else {
        badge.textContent = "Deep Idle (motion off)";
        badge.className = "pill pill-neutral";
        title.textContent = "Camera stopped (Deep Idle)";
        sub.textContent = "The camera is fully off and ignores motion. Press Start Stream or Capture to resume.";
      }
    }
    applyFit();
  }

  // ---- Battery ----
  function batteryIconSvg(pct, level, charging, noBattery) {
    const color = level === "critical" || level === "low" ? "#ef4444" : level === "medium" ? "#f59e0b" : "#22c55e";
    if (noBattery) {
      return '<svg viewBox="0 0 28 14" width="26" height="14" fill="none" stroke="currentColor" stroke-width="1.6">' +
        '<path d="M8 3v3M14 3v3M6 6h10v2a5 5 0 0 1-10 0z"/><path d="M11 13v-1" /></svg>';
    }
    const fillW = Math.max(0, Math.min(18, (18 * (pct || 0)) / 100));
    const bolt = charging
      ? '<polygon points="13,2.5 8,8 11.2,8 10,12 16,6.2 12.6,6.2" fill="#ffffff" stroke="#0f1115" stroke-width="0.6"/>'
      : "";
    return '<svg viewBox="0 0 28 14" width="28" height="14" fill="none" stroke="currentColor" stroke-width="1.4">' +
      '<rect x="1" y="1.5" width="22" height="11" rx="2.5"/>' +
      '<rect x="24" y="4.5" width="2.5" height="5" rx="1" fill="currentColor" stroke="none"/>' +
      `<rect x="3" y="3.5" width="${fillW}" height="7" rx="1" fill="${color}" stroke="none"/>` +
      bolt + "</svg>";
  }

  function renderBattery(bat) {
    const pill = $("batteryPill");
    const icon = $("batteryIcon");
    const text = $("batteryText");
    const est = bat.estimate_kind === "model" ? "~" : "";
    if (bat.available) {
      const pct = Math.round(bat.percentage);
      icon.innerHTML = batteryIconSvg(pct, bat.level, bat.state === "charging", false);
      let label = `${pct}%`;
      let title = bat.message || "";
      if (bat.state === "charging") {
        const t = bat.eta_charge_minutes !== null && bat.eta_charge_minutes !== undefined
          ? ` ${est}${formatMinutes(bat.eta_charge_minutes)} to full` : "";
        label += ` Charging${t}`;
        title = `Charging${t ? " - " + t.trim() : ""}`;
      } else if (bat.state === "full") {
        label += " Full";
        title = "Battery full";
      } else if (bat.state === "unavailable") {
        label += " (stale)";
        title = bat.message;
      } else {
        const t = bat.remaining_minutes !== null && bat.remaining_minutes !== undefined
          ? ` ${est}${formatMinutes(bat.remaining_minutes)} left` : "";
        label += ` On battery${t}`;
        title = `On battery${t ? " - " + t.trim() : ""}`;
      }
      text.textContent = label;
      pill.title = title;
      pill.className = "pill battery-pill " + (
        bat.state === "unavailable" ? "pill-warn" :
        bat.level === "critical" || bat.level === "low" ? "pill-offline" :
        bat.level === "medium" ? "pill-warn" :
        bat.state === "charging" ? "pill-active" : "pill-online"
      );
    } else if (bat.state === "unavailable") {
      icon.innerHTML = batteryIconSvg(0, "low", false, true);
      text.textContent = "Battery n/a";
      pill.title = bat.message || "Battery reading unavailable";
      pill.className = "pill battery-pill pill-warn";
    } else {
      icon.innerHTML = batteryIconSvg(0, "good", false, true);
      text.textContent = "No battery data";
      pill.title = (bat.message || "No battery module detected") + " - click for details";
      pill.className = "pill battery-pill pill-warn";
    }
  }

  // ---- Telemetry polling ----
  async function refreshStatus() {
    try {
      const data = await api("/api/status");
      state.lastStatusOk = true;
      state.failedPolls = 0;
      if (state.power === "reboot") {
        // Reload only after the device was seen offline and is now back
        if (state.sawOffline) window.location.reload();
        return;
      }
      if (state.power) return;
      const sys = data.system || {};
      const cam = data.camera || {};
      const bat = sys.battery || {};

      $("onlineBadge").className = "pill pill-online";
      $("onlineText").textContent = "Online";
      $("lastSeenVal").textContent = formatTime(data.last_seen_iso, sys.time_synced);
      $("viewersVal").textContent = String(cam.active_viewers || 0);
      $("ramVal").textContent = sys.mem ? `${sys.mem.available_mb} MB` : "--";
      $("cpuVal").textContent = sys.cpu_pct !== undefined ? `${sys.cpu_pct}%` : "--";

      const tp = $("tempPill");
      if (sys.temp_c !== null && sys.temp_c !== undefined) {
        tp.textContent = `${sys.temp_c} C`;
        tp.className = "pill " + (
          sys.thermal_level === "critical" ? "pill-offline" :
          sys.thermal_level === "warn" ? "pill-warn" : "pill-neutral"
        );
      }

      const thr = sys.throttled || {};
      const vv = $("voltVal");
      if (thr.under_voltage_now) {
        vv.textContent = "LOW VOLT!";
        vv.style.color = "#fca5a5";
      } else if (thr.under_voltage_ever) {
        vv.textContent = "Past Dip";
        vv.style.color = "#fcd34d";
      } else {
        vv.textContent = "OK";
        vv.style.color = "#86efac";
      }

      renderBattery(bat);

      // Alert banner: storage, voltage, heat, low battery
      const ab = $("alertBanner");
      const alerts = [];
      let severity = "warn";
      if (sys.disk && sys.disk.level === "critical") {
        alerts.push(`Storage nearly full (${sys.disk.used_pct}% used, ${sys.disk.free_gb} GB free). Delete scans to capture more.`);
        severity = "error";
      } else if (sys.disk && sys.disk.level === "warn") {
        alerts.push(`Storage warning: ${sys.disk.used_pct}% used (${sys.disk.free_gb} GB free).`);
      }
      if (thr.under_voltage_now) {
        alerts.push("Under-voltage detected! Use a 5V 2.5A-3A power supply.");
        severity = "error";
      }
      if (sys.thermal_level === "critical") {
        alerts.push(`High CPU temperature (${sys.temp_c} C): live stream temporarily downgraded.`);
        severity = "error";
      }
      if (bat.available && bat.state === "on_battery") {
        if (bat.level === "critical" || bat.percentage <= 10) {
          alerts.push(`Battery critical (${Math.round(bat.percentage)}%). Plug in the charger now.`);
          severity = "error";
        } else if (bat.percentage <= 20) {
          alerts.push(`Battery low (${Math.round(bat.percentage)}%). Connect the charger soon.`);
          if (!state.lowBatteryToastShown) {
            state.lowBatteryToastShown = true;
            showToast(`Battery low: ${Math.round(bat.percentage)}%`, "warn", 6000);
          }
        }
      } else if (bat.available && bat.percentage > 25) {
        state.lowBatteryToastShown = false;
      }
      if (alerts.length) {
        ab.textContent = alerts.join(" | ");
        ab.className = "banner " + (severity === "error" ? "banner-error" : "banner-warn");
      } else {
        ab.classList.add("hidden");
      }

      // Optional low-battery safe shutdown countdown
      const ash = data.auto_shutdown || {};
      const asb = $("autoShutdownBanner");
      if (ash.pending) {
        $("autoShutdownText").textContent =
          `Battery at or below ${ash.threshold_pct}%: safe shutdown in ${ash.seconds_left} s.`;
        asb.classList.remove("hidden");
      } else {
        asb.classList.add("hidden");
      }

      const bs = $("setBatteryShutdown");
      if (bs && document.activeElement !== bs && data.settings) {
        bs.checked = !!data.settings.battery_auto_shutdown;
      }

      renderStreamState(cam);
      renderStorage(sys.disk);
      renderSystemTab(sys, bat);
    } catch (err) {
      state.failedPolls += 1;
      if (state.power) state.sawOffline = true;
      if (state.lastStatusOk) {
        state.lastStatusOk = false;
        $("onlineBadge").className = "pill pill-offline";
        $("onlineText").textContent = "Offline";
      }
      if (state.power === "shutdown" && state.failedPolls >= 2) {
        showPowerOverlay("off");
      }
    }
  }

  function renderStorage(disk) {
    if (!disk) return;
    $("storageText").textContent = `Free: ${disk.free_gb} / ${disk.total_gb} GB`;
    $("storagePct").textContent = `${disk.used_pct}%`;
    const bar = $("storageBar");
    bar.style.width = `${Math.min(100, disk.used_pct)}%`;
    bar.className = "progress-fill" + (
      disk.level === "critical" ? " critical" : disk.level === "warn" ? " warn" : ""
    );
  }

  function renderSystemTab(sys, bat) {
    const grid = $("systemStatsGrid");
    if (!grid) return;
    const mem = sys.mem || {};
    const thr = sys.throttled || {};
    const cards = [
      ["CPU Temp", sys.temp_c !== null ? `${sys.temp_c} C` : "--"],
      ["CPU Usage", `${sys.cpu_pct ?? "--"}%`],
      ["RAM Used / Total", `${mem.used_mb ?? "--"} / ${mem.total_mb ?? "--"} MB`],
      ["RAM Free", `${mem.available_mb ?? "--"} MB`],
      ["Swap Used", `${mem.swap_used_mb ?? 0} / ${mem.swap_total_mb ?? 0} MB`],
      ["Throttle Flags", thr.raw || "--"],
      ["Uptime", formatDuration(sys.uptime_sec)],
      ["Clock Sync", sys.time_synced ? "Synced (NTP/RTC)" : "Not synced"],
    ];
    grid.innerHTML = cards.map(([k, v]) =>
      `<div class="kv-card"><div class="kv-k">${esc(k)}</div><div class="kv-v">${esc(v)}</div></div>`
    ).join("");

    const box = $("batteryDetailBox");
    if (bat.available) {
      const stateTxt = {
        charging: "Charging", full: "Full", on_battery: "On battery", unavailable: "Unavailable (stale)"
      }[bat.state] || bat.state;
      const pluggedTxt = bat.plugged === true ? "Yes (external power)" : bat.plugged === false ? "No (on battery)" : "Unknown";
      const est = bat.estimate_kind === "model" ? " (rough estimate)" : "";
      const etaTxt = bat.state === "charging"
        ? `Time to full: ${formatMinutes(bat.eta_charge_minutes)}${est}`
        : bat.state === "full" ? "Fully charged"
        : `Remaining runtime: ${formatMinutes(bat.remaining_minutes)}${est}`;
      box.innerHTML = `
        <div class="kv-grid">
          <div class="kv-card"><div class="kv-k">Charge Level</div><div class="kv-v">${esc(bat.percentage)}%</div></div>
          <div class="kv-card"><div class="kv-k">Status</div><div class="kv-v">${esc(stateTxt)}</div></div>
          <div class="kv-card"><div class="kv-k">Charger Plugged In</div><div class="kv-v">${esc(pluggedTxt)}</div></div>
          <div class="kv-card"><div class="kv-k">Estimate</div><div class="kv-v">${esc(etaTxt)}</div></div>
        </div>
        <div class="muted">Model: ${esc(bat.model || "PiSugar")} | Source: ${esc(bat.source)} | Capacity: ${esc(bat.capacity_mah)} mAh${bat.stale ? " | stale reading" : ""}</div>
      `;
    } else if (bat.state === "unavailable") {
      box.textContent = bat.message || "Battery reading unavailable.";
    } else {
      box.textContent = bat.message || "Direct AC power (no battery module detected).";
    }
  }

  // ---- Gallery ----
  async function loadGallery() {
    try {
      const data = await api("/api/images");
      state.images = data.images || [];
      renderStorage(data.disk);
      renderGallery();
    } catch (err) {
      showToast("Failed to load gallery.", "err");
    }
  }

  // Background refresh: re-render only when something actually changed (no flicker, no blocking)
  async function refreshGalleryQuiet() {
    try {
      const data = await api("/api/images");
      const fresh = data.images || [];
      const sig = (arr) => arr.map((i) => `${i.id}:${i.rev || 0}`).join(",");
      renderStorage(data.disk);
      if (sig(fresh) !== sig(state.images)) {
        state.images = fresh;
        renderGallery();
      }
      if (state.sideTab === "videos" || state.recording) {
        const vd = await api("/api/videos");
        const vs = (a) => a.map((v) => `${v.id}:${v.status}:${v.size_bytes}`).join(",");
        if (vs(vd.videos || []) !== vs(state.videos)) {
          state.videos = vd.videos || [];
          renderVideos();
        }
      }
    } catch (_) {}
  }

  function updateSelectionUI() {
    const cnt = state.selectedIds.size;
    const delBtn = $("deleteSelectedBtn");
    delBtn.textContent = `Delete (${cnt})`;
    delBtn.classList.toggle("hidden", cnt === 0);
    $("selectAllBtn").textContent =
      cnt > 0 && cnt === state.images.length ? "Clear" : "Select All";
  }

  function makeCard(img) {
    const card = document.createElement("div");
    card.className = "scan-card";
    card.dataset.id = String(img.id);

    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.checked = state.selectedIds.has(img.id);
    chk.addEventListener("click", (e) => {
      e.stopPropagation();
      if (chk.checked) state.selectedIds.add(img.id);
      else state.selectedIds.delete(img.id);
      updateSelectionUI();
    });

    const thumb = document.createElement("img");
    thumb.className = "scan-thumb";
    thumb.src = thumbUrl(img);
    thumb.decoding = "async";
    thumb.alt = img.display_name;

    const info = document.createElement("div");
    info.className = "scan-info";
    const tags = [];
    if (img.is_blurry) tags.push('<span class="scan-tag">Blurry</span>');
    if (img.deskewed) tags.push('<span class="scan-tag ok">Cropped</span>');
    info.innerHTML = `
      <div class="scan-name">${esc(img.display_name)}</div>
      <div class="scan-meta">${esc(img.resolution_label)} &bull; ${formatBytes(img.size_bytes)}</div>
      <div class="scan-meta">${esc(formatTime(img.captured_at, img.time_synced))}</div>
      <div>${tags.join("")}</div>
    `;

    const actions = document.createElement("div");
    actions.className = "scan-card-actions";
    const dl = document.createElement("a");
    dl.href = `/api/images/${img.id}/download`;
    dl.className = "btn btn-sm btn-ghost";
    dl.title = "Download " + img.filename;
    dl.textContent = "DL";
    dl.addEventListener("click", (e) => e.stopPropagation());

    const del = document.createElement("button");
    del.className = "btn btn-sm btn-ghost";
    del.title = "Delete";
    del.textContent = "X";
    del.addEventListener("click", (e) => {
      e.stopPropagation();
      askConfirm("Delete Scan", `Delete ${img.display_name}?`, () => deleteIds([img.id]));
    });
    actions.append(dl, del);

    card.addEventListener("click", () => openViewer(img.id));
    card.append(chk, thumb, info, actions);
    return card;
  }

  function makePendingCard() {
    const card = document.createElement("div");
    card.className = "scan-card pending";
    card.id = "pendingCard";
    card.innerHTML = '<div></div><div class="spinner spinner-sm"></div><div class="scan-info"><div class="scan-name">Capturing...</div><div class="scan-meta">Hold steady</div></div><div></div>';
    return card;
  }

  function renderGallery() {
    const list = $("galleryList");
    $("scanCount").textContent = String(state.images.length);
    list.innerHTML = "";
    if (state.pendingCapture) list.appendChild(makePendingCard());
    if (!state.images.length && !state.pendingCapture) {
      list.innerHTML = '<div class="empty-state">No scans yet. Capture an A4 page to see it here.</div>';
      updateSelectionUI();
      return;
    }
    const frag = document.createDocumentFragment();
    for (const img of state.images) frag.appendChild(makeCard(img));
    list.appendChild(frag);
    updateSelectionUI();
  }

  function setPending(on) {
    state.pendingCapture = on;
    const list = $("galleryList");
    const existing = $("pendingCard");
    if (on) {
      const empty = list.querySelector(".empty-state");
      if (empty) empty.remove();
      if (!existing) list.prepend(makePendingCard());
    } else if (existing) {
      existing.remove();
    }
  }

  // Add one new scan to the top of the gallery without re-fetching the whole list
  function prependImage(img) {
    state.images = state.images.filter((i) => i.id !== img.id);
    state.images.unshift(img);
    const list = $("galleryList");
    const empty = list.querySelector(".empty-state");
    if (empty) empty.remove();
    const card = makeCard(img);
    const pending = $("pendingCard");
    if (pending) pending.replaceWith(card);
    else list.prepend(card);
    $("scanCount").textContent = String(state.images.length);
    updateSelectionUI();
    return card;
  }

  function refreshCardThumb(img) {
    const card = document.querySelector(`.scan-card[data-id="${img.id}"] .scan-thumb`);
    if (card) card.src = thumbUrl(img);
  }

  async function deleteIds(ids, afterViewerDelete) {
    try {
      const res = await api("/api/images/delete", { method: "POST", body: { ids } });
      ids.forEach((id) => state.selectedIds.delete(id));
      showToast(`Deleted ${res.deleted_count} scan(s).`, "ok");
      const wasViewing = isOpen("previewModal");
      const curIdx = viewer.index;
      state.images = state.images.filter((i) => !ids.includes(i.id));
      renderGallery();
      if (wasViewing) {
        if (!state.images.length) {
          closeViewer();
        } else if (afterViewerDelete || ids.includes(viewer.currentId)) {
          viewer.index = Math.min(curIdx, state.images.length - 1);
          showViewerImage();
        } else {
          viewer.index = state.images.findIndex((i) => i.id === viewer.currentId);
          updateViewerChrome();
        }
      }
      refreshGalleryQuiet();
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  // ---- Image viewer: zoom / pan / rotate / navigate / delete ----
  const viewer = {
    index: -1,
    currentId: null,
    scale: 1,
    x: 0,
    y: 0,
    fit: 1,
    natW: 0,
    natH: 0,
    pointers: new Map(),
    drag: null,
    pinch: null,
    moved: false,
    lastTap: { t: 0, x: 0, y: 0 },
    busy: false,
  };
  const ZOOM_MAX = 4;
  const ZOOM_MIN = 0.25;

  function viewerImage() {
    return state.images[viewer.index] || null;
  }

  function stageRect() {
    return $("viewerStage").getBoundingClientRect();
  }

  function openViewer(id) {
    const idx = state.images.findIndex((i) => i.id === id);
    if (idx < 0) return;
    viewer.index = idx;
    openModal("previewModal");
    showViewerImage();
  }

  function closeViewer() {
    closeModal("previewModal");
    $("previewImg").removeAttribute("src");
    viewer.index = -1;
    viewer.currentId = null;
    viewer.pointers.clear();
  }

  function updateViewerChrome() {
    const im = viewerImage();
    if (!im) return;
    viewer.currentId = im.id;
    $("previewTitle").textContent = im.display_name;
    $("viewerCounter").textContent = `${viewer.index + 1} / ${state.images.length}`;
    $("previewDownloadBtn").href = `/api/images/${im.id}/download`;
    $("previewMeta").textContent =
      `${im.filename} | ${im.width}x${im.height} (${im.resolution_label}) | Mode: ${im.mode} | ` +
      `Size: ${formatBytes(im.size_bytes)} | Sharpness: ${im.sharpness} | ` +
      `Auto-crop: ${im.deskewed ? "Yes" : "No"} | By: ${im.captured_by} | ` +
      `Captured: ${formatTime(im.captured_at, im.time_synced)}`;
    $("viewerPrevBtn").disabled = viewer.index <= 0;
    $("viewerNextBtn").disabled = viewer.index >= state.images.length - 1;
    $("viewerPrevBtn").classList.toggle("hidden", state.images.length < 2);
    $("viewerNextBtn").classList.toggle("hidden", state.images.length < 2);
  }

  function showViewerImage() {
    const im = viewerImage();
    if (!im) {
      closeViewer();
      return;
    }
    updateViewerChrome();
    const el = $("previewImg");
    el.style.visibility = "hidden";
    el.onload = () => {
      viewer.natW = el.naturalWidth;
      viewer.natH = el.naturalHeight;
      el.style.width = viewer.natW + "px";
      el.style.height = viewer.natH + "px";
      fitToScreen();
      el.style.visibility = "visible";
      preloadNeighbors();
    };
    el.src = fileUrl(im);
  }

  function preloadNeighbors() {
    [viewer.index - 1, viewer.index + 1].forEach((i) => {
      const im = state.images[i];
      if (im) {
        const p = new Image();
        p.src = fileUrl(im);
      }
    });
  }

  function computeFit() {
    const r = stageRect();
    if (!viewer.natW || !viewer.natH || !r.width || !r.height) return 1;
    return Math.min(r.width / viewer.natW, r.height / viewer.natH);
  }

  function clampPan() {
    const r = stageRect();
    const sw = viewer.natW * viewer.scale;
    const sh = viewer.natH * viewer.scale;
    viewer.x = sw <= r.width ? (r.width - sw) / 2 : Math.min(0, Math.max(r.width - sw, viewer.x));
    viewer.y = sh <= r.height ? (r.height - sh) / 2 : Math.min(0, Math.max(r.height - sh, viewer.y));
  }

  function applyTransform() {
    clampPan();
    $("previewImg").style.transform = `translate(${viewer.x}px, ${viewer.y}px) scale(${viewer.scale})`;
    const atFit = Math.abs(viewer.scale - viewer.fit) < 0.002;
    $("viewerFitBtn").textContent = `${atFit ? "Fit " : ""}${Math.round(viewer.scale * 100)}%`;
  }

  function fitToScreen() {
    viewer.fit = computeFit();
    viewer.scale = viewer.fit;
    viewer.x = 0;
    viewer.y = 0;
    applyTransform();
  }

  function zoomAt(cx, cy, newScale) {
    const lo = Math.min(ZOOM_MIN, viewer.fit);
    const hi = Math.max(ZOOM_MAX, viewer.fit);
    const s = Math.min(hi, Math.max(lo, newScale));
    const k = s / viewer.scale;
    viewer.x = cx - (cx - viewer.x) * k;
    viewer.y = cy - (cy - viewer.y) * k;
    viewer.scale = s;
    applyTransform();
  }

  function zoomCenter(factor) {
    const r = stageRect();
    zoomAt(r.width / 2, r.height / 2, viewer.scale * factor);
  }

  function toggleFitActual(cx, cy) {
    if (Math.abs(viewer.scale - viewer.fit) < 0.002) zoomAt(cx, cy, 1);
    else fitToScreen();
  }

  function isZoomed() {
    return viewer.scale > viewer.fit + 0.002;
  }

  function navigate(delta) {
    const next = viewer.index + delta;
    if (next < 0 || next >= state.images.length) return;
    viewer.index = next;
    showViewerImage();
  }

  async function rotateCurrent(direction) {
    const im = viewerImage();
    if (!im || viewer.busy) return;
    viewer.busy = true;
    $("viewerRotLeftBtn").disabled = true;
    $("viewerRotRightBtn").disabled = true;
    try {
      const res = await api(`/api/images/${im.id}/rotate`, { method: "POST", body: { direction } });
      state.images[viewer.index] = res.image;
      refreshCardThumb(res.image);
      showViewerImage(); // reloads the rotated file and resets the view to Fit
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      viewer.busy = false;
      $("viewerRotLeftBtn").disabled = false;
      $("viewerRotRightBtn").disabled = false;
    }
  }

  function deleteCurrent() {
    const im = viewerImage();
    if (!im) return;
    askConfirm("Delete Scan", `Permanently delete ${im.display_name}?`, () => deleteIds([im.id], true));
  }

  function pointInImage(px, py) {
    const r = stageRect();
    const lx = px - r.left;
    const ly = py - r.top;
    return (
      lx >= viewer.x && lx <= viewer.x + viewer.natW * viewer.scale &&
      ly >= viewer.y && ly <= viewer.y + viewer.natH * viewer.scale
    );
  }

  function wireViewer() {
    const stage = $("viewerStage");

    stage.addEventListener("wheel", (e) => {
      e.preventDefault();
      const r = stageRect();
      const k = Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0016));
      zoomAt(e.clientX - r.left, e.clientY - r.top, viewer.scale * k);
    }, { passive: false });

    stage.addEventListener("pointerdown", (e) => {
      if (e.target.closest(".viewer-nav")) return;
      stage.setPointerCapture(e.pointerId);
      viewer.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      viewer.moved = false;
      if (viewer.pointers.size === 1) {
        viewer.drag = { sx: e.clientX, sy: e.clientY, ox: viewer.x, oy: viewer.y };
        viewer.pinch = null;
      } else if (viewer.pointers.size === 2) {
        const pts = Array.from(viewer.pointers.values());
        viewer.pinch = {
          dist: Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1,
          scale: viewer.scale,
        };
        viewer.drag = null;
      }
    });

    stage.addEventListener("pointermove", (e) => {
      if (!viewer.pointers.has(e.pointerId)) return;
      viewer.pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (viewer.pinch && viewer.pointers.size >= 2) {
        const pts = Array.from(viewer.pointers.values());
        const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
        const r = stageRect();
        const cx = (pts[0].x + pts[1].x) / 2 - r.left;
        const cy = (pts[0].y + pts[1].y) / 2 - r.top;
        viewer.moved = true;
        zoomAt(cx, cy, viewer.pinch.scale * (dist / viewer.pinch.dist));
      } else if (viewer.drag) {
        const dx = e.clientX - viewer.drag.sx;
        const dy = e.clientY - viewer.drag.sy;
        if (Math.abs(dx) > 5 || Math.abs(dy) > 5) viewer.moved = true;
        if (isZoomed()) {
          viewer.x = viewer.drag.ox + dx;
          viewer.y = viewer.drag.oy + dy;
          applyTransform();
        }
      }
    });

    const endPointer = (e) => {
      if (!viewer.pointers.has(e.pointerId)) return;
      const drag = viewer.drag;
      viewer.pointers.delete(e.pointerId);
      if (viewer.pointers.size < 2) viewer.pinch = null;
      if (viewer.pointers.size === 0) {
        viewer.drag = null;
        if (drag && e.type === "pointerup") {
          const dx = e.clientX - drag.sx;
          const dy = e.clientY - drag.sy;
          if (!isZoomed() && Math.abs(dx) > 60 && Math.abs(dx) > 1.5 * Math.abs(dy)) {
            navigate(dx < 0 ? 1 : -1); // swipe left = next
            return;
          }
          if (!viewer.moved) {
            const now = Date.now();
            const lt = viewer.lastTap;
            const r = stageRect();
            if (now - lt.t < 320 && Math.hypot(e.clientX - lt.x, e.clientY - lt.y) < 28) {
              viewer.lastTap = { t: 0, x: 0, y: 0 };
              toggleFitActual(e.clientX - r.left, e.clientY - r.top);
              return;
            }
            viewer.lastTap = { t: now, x: e.clientX, y: e.clientY };
            // A mouse click on the empty area around the picture closes the viewer
            if (e.pointerType === "mouse" && !pointInImage(e.clientX, e.clientY)) closeViewer();
          }
        }
      }
    };
    stage.addEventListener("pointerup", endPointer);
    stage.addEventListener("pointercancel", endPointer);

    $("viewerZoomInBtn").addEventListener("click", () => zoomCenter(1.25));
    $("viewerZoomOutBtn").addEventListener("click", () => zoomCenter(0.8));
    $("viewerFitBtn").addEventListener("click", () => {
      const r = stageRect();
      toggleFitActual(r.width / 2, r.height / 2);
    });
    $("viewerRotLeftBtn").addEventListener("click", () => rotateCurrent("left"));
    $("viewerRotRightBtn").addEventListener("click", () => rotateCurrent("right"));
    $("viewerPrevBtn").addEventListener("click", () => navigate(-1));
    $("viewerNextBtn").addEventListener("click", () => navigate(1));
    $("viewerCloseBtn").addEventListener("click", closeViewer);
    $("previewDeleteBtn").addEventListener("click", deleteCurrent);

    window.addEventListener("resize", () => {
      if (isOpen("previewModal") && viewer.natW) {
        const wasFit = Math.abs(viewer.scale - viewer.fit) < 0.002;
        viewer.fit = computeFit();
        if (wasFit) viewer.scale = viewer.fit;
        applyTransform();
      }
      applyFit();
    });
  }

  function typingInField(e) {
    const t = e.target;
    if (!t || !t.tagName) return false;
    const tag = t.tagName.toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || t.isContentEditable;
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (isOpen("confirmModal")) closeModal("confirmModal");
      else if (isOpen("videoModal")) closeVideo();
      else if (isOpen("previewModal")) closeViewer();
      else if (isOpen("settingsModal")) closeModal("settingsModal");
      return;
    }
    // The viewer ignores shortcuts while a confirmation dialog or an input field is active
    if (!isOpen("previewModal") || isOpen("confirmModal") || typingInField(e)) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const step = 80;
    switch (e.key) {
      case "+":
      case "=":
        e.preventDefault();
        zoomCenter(1.25);
        break;
      case "-":
      case "_":
        e.preventDefault();
        zoomCenter(0.8);
        break;
      case "0":
        e.preventDefault();
        fitToScreen();
        break;
      case "r":
      case "R":
        e.preventDefault();
        rotateCurrent(e.shiftKey ? "left" : "right");
        break;
      case "Delete":
        e.preventDefault();
        deleteCurrent();
        break;
      case "PageUp":
        e.preventDefault();
        navigate(-1);
        break;
      case "PageDown":
        e.preventDefault();
        navigate(1);
        break;
      case "ArrowLeft":
        e.preventDefault();
        if (isZoomed()) { viewer.x += step; applyTransform(); } else navigate(-1);
        break;
      case "ArrowRight":
        e.preventDefault();
        if (isZoomed()) { viewer.x -= step; applyTransform(); } else navigate(1);
        break;
      case "ArrowUp":
        if (isZoomed()) { e.preventDefault(); viewer.y += step; applyTransform(); }
        break;
      case "ArrowDown":
        if (isZoomed()) { e.preventDefault(); viewer.y -= step; applyTransform(); }
        break;
      default:
        break;
    }
  });

  // ---- Controls ----
  async function loadInitialSettings() {
    try {
      const data = await api("/api/settings");
      const s = data.settings;
      if (s.capture_quality) $("captureQualitySelect").value = s.capture_quality;
      if (s.capture_mode) $("captureModeSelect").value = s.capture_mode;
      $("autoCropChk").checked = !!s.auto_crop;
      if ($("setSleepTimeout")) $("setSleepTimeout").value = s.sleep_timeout_sec;
      if ($("setAutoPrune")) $("setAutoPrune").checked = !!s.auto_prune;
      if ($("setBatteryShutdown")) $("setBatteryShutdown").checked = !!s.battery_auto_shutdown;
      if ($("githubRepoInput")) $("githubRepoInput").value = s.github_repo || "";
    } catch (_) {}
  }

  async function loadUsers() {
    if (user.role !== "admin") return;
    try {
      const data = await api("/api/users");
      const list = $("usersList");
      list.innerHTML = "";
      for (const u of data.users) {
        const row = document.createElement("div");
        row.className = "user-row";
        row.innerHTML = `
          <div><strong>${esc(u.username)}</strong> <span class="badge">${esc(u.role)}</span></div>
          ${u.id !== user.id ? `<button class="btn btn-danger btn-sm" data-uid="${u.id}">Remove</button>` : '<span class="muted">You</span>'}
        `;
        const btn = row.querySelector("button");
        if (btn) {
          btn.addEventListener("click", () => {
            askConfirm("Remove User", `Delete account '${u.username}'?`, async () => {
              try {
                await api(`/api/users/${u.id}`, { method: "DELETE" });
                showToast("User removed.");
                loadUsers();
              } catch (err) {
                showToast(err.message, "err");
              }
            });
          });
        }
        list.appendChild(row);
      }
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  async function loadNetwork() {
    if (user.role !== "admin") return;
    try {
      const d = await api("/api/network/status");
      const ts = d.tailscale || {};
      const wifi = d.wifi || {};
      $("networkInfoGrid").innerHTML = [
        ["Wi-Fi SSID", wifi.ssid || "Disconnected"],
        ["Local IP", d.local_ip || "--"],
        ["Local URL", d.local_url || "--"],
        ["Tailscale", ts.connected ? `Connected (${ts.ip})` : (ts.installed ? "Not connected" : "Not installed")],
        ["Hotspot Mode", wifi.hotspot_active ? `ACTIVE (${d.hotspot_ssid})` : "Off"],
      ].map(([k, v]) =>
        `<div class="kv-card"><div class="kv-k">${esc(k)}</div><div class="kv-v">${esc(v)}</div></div>`
      ).join("");
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  // ---- Power overlay ----
  function showPowerOverlay(kind) {
    const ov = $("powerOverlay");
    const spinner = $("powerSpinner");
    if (kind === "shutdown") {
      state.power = "shutdown";
      $("powerTitle").textContent = "Shutting down";
      $("powerText").textContent = "Shutting down - safe to unplug when the green LED stops blinking.";
      spinner.classList.remove("hidden");
    } else if (kind === "reboot") {
      state.power = "reboot";
      $("powerTitle").textContent = "Rebooting";
      $("powerText").textContent = "The page reloads automatically when the device is back (about 30-60 seconds).";
      spinner.classList.remove("hidden");
    } else {
      $("powerTitle").textContent = "Powered off";
      $("powerText").textContent = "The device is offline. It is safe to unplug the power now.";
      spinner.classList.add("hidden");
    }
    ov.classList.remove("hidden");
    $("liveStream").removeAttribute("src");
  }

  function triggerShutdown() {
    askConfirm(
      "Shutdown Raspberry Pi",
      "This powers off the Raspberry Pi and disconnects all users. Turning it back on needs a power cycle (unplug and replug, or the PiSugar switch).",
      () => {
        // Second, explicit confirmation (the first dialog closes before this one opens)
        setTimeout(() => askConfirm(
          "Are you sure?",
          "Last check: shut the device down now?",
          async () => {
            try {
              const res = await api("/api/system/shutdown", { method: "POST" });
              showToast(res.message, "warn", 6000);
              showPowerOverlay("shutdown");
            } catch (err) {
              showToast(err.message, "err", 7000);
            }
          }
        ), 50);
      }
    );
  }

  // ---- Capture ----
  async function doCapture() {
    const btns = [$("captureBtn"), $("playerCaptureBtn")];
    const ov = $("captureOverlay");
    const flash = $("shutterFlash");
    if (state.pendingCapture) return;
    btns.forEach((b) => (b.disabled = true));
    ov.classList.remove("hidden");
    setPending(true);
    const t0 = performance.now();
    try {
      const res = await api("/api/capture", {
        method: "POST",
        body: {
          quality: $("captureQualitySelect").value,
          mode: $("captureModeSelect").value,
          auto_crop: $("autoCropChk").checked,
        },
      });
      const tResp = performance.now();
      ov.classList.add("hidden");
      flash.classList.remove("hidden");
      setTimeout(() => flash.classList.add("hidden"), 140);

      const im = res.image;
      state.pendingCapture = false;
      const card = prependImage(im);
      const thumb = card.querySelector(".scan-thumb");
      const reportTiming = () => {
        const visible = Math.round(performance.now() - tResp);
        api("/api/client-timing", {
          method: "POST",
          body: { name: im.display_name, capture_ms: Math.round(tResp - t0), visible_ms: visible },
        }).catch(() => {});
      };
      if (thumb.complete) reportTiming();
      else thumb.addEventListener("load", reportTiming, { once: true });

      if (im.notice) {
        showToast(im.notice, "warn", 6500);
      } else if (im.is_blurry) {
        showToast(`Saved ${im.display_name}, but it may be blurry - you can retake it.`, "warn", 5000);
      } else {
        showToast(`Saved ${im.display_name}${im.deskewed ? " (auto-cropped)" : ""}.`, "ok");
      }
      if (window.innerWidth <= 900) {
        state.sidebarOpen = true;
        syncSidebar();
      }
      // Full refresh happens quietly in the background
      setTimeout(refreshGalleryQuiet, 1500);
    } catch (err) {
      setPending(false);
      showToast(err.message, "err", 5500);
    } finally {
      state.pendingCapture = false;
      setPending(false);
      ov.classList.add("hidden");
      btns.forEach((b) => (b.disabled = false));
      refreshStatus();
    }
  }

  // ---- Wire Events ----
  $("toggleSidebarBtn").addEventListener("click", () => {
    state.sidebarOpen = !state.sidebarOpen;
    syncSidebar();
  });
  $("closeSidebarBtn").addEventListener("click", () => {
    state.sidebarOpen = false;
    syncSidebar();
  });

  $("logoutBtn").addEventListener("click", async () => {
    await api("/api/logout", { method: "POST" }).catch(() => {});
    window.location.href = "/login";
  });

  $("fullscreenBtn").addEventListener("click", () => {
    const el = $("playerWrap");
    if (!document.fullscreenElement) {
      el.requestFullscreen && el.requestFullscreen();
    } else {
      document.exitFullscreen && document.exitFullscreen();
    }
  });
  document.addEventListener("fullscreenchange", applyFit);

  $("fitToggleBtn").addEventListener("click", () => {
    prefs.fit = effectiveFill() ? "fit" : "fill";
    savePrefs();
    applyFit();
  });

  $("guideBtn").addEventListener("click", () => {
    prefs.guide = prefs.guide === "portrait" ? "landscape" : prefs.guide === "landscape" ? "off" : "portrait";
    savePrefs();
    updateGuide();
  });

  $("liveStream").addEventListener("load", updateGuide);

  $("streamToggleBtn").addEventListener("click", async () => {
    try {
      if (state.streamActive) {
        const res = await api("/api/stream/stop", { method: "POST" });
        const modeTxt = res.state === "motion_standby" ? "Standby (motion on)" : "Deep Idle (motion off)";
        showToast(`Stream stopped -> ${modeTxt}.`);
      } else {
        await api("/api/stream/start", { method: "POST" });
        showToast("Live stream started.");
      }
      refreshStatus();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  $("motionWakeChk").addEventListener("change", async (e) => {
    const enabled = e.target.checked;
    try {
      const res = await api("/api/motion-wake", { method: "POST", body: { enabled } });
      renderStreamState(res.camera);
      showToast(enabled ? "Motion Wake On: the camera wakes when it sees movement." : "Motion Wake Off: the camera ignores movement.");
    } catch (err) {
      e.target.checked = !enabled;
      showToast(err.message, "err");
    }
  });

  $("motionLevelSelect").addEventListener("change", async (e) => {
    try {
      const res = await api("/api/motion-wake", { method: "POST", body: { level: e.target.value } });
      renderStreamState(res.camera);
      showToast(`Motion sensitivity: ${e.target.value}.`);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  $("cameraResSelect").addEventListener("change", async (e) => {
    try {
      await api("/api/stream/quality", { method: "POST", body: { quality: e.target.value } });
      showToast(`Camera view ${e.target.value} (16:9, lower frame rate to save heat and power).`);
      state.streamActive = false; // reconnect the stream with the new frame size
      refreshStatus();
    } catch (err) {
      showToast(err.message, "err");
      refreshStatus();
    }
  });

  $("snapQualitySelect").addEventListener("change", () => {});
  $("snapshotBtn").addEventListener("click", doSnapshot);
  $("recordBtn").addEventListener("click", toggleRecording);
  $("playerRecordBtn").addEventListener("click", toggleRecording);
  $("modeScannerBtn").addEventListener("click", () => setMode("scanner"));
  $("modeCameraBtn").addEventListener("click", () => setMode("camera"));
  $("sideTabPhotos").addEventListener("click", () => setSideTab("photos"));
  $("sideTabVideos").addEventListener("click", () => setSideTab("videos"));
  $("videoCloseBtn").addEventListener("click", closeVideo);
  $("videoDeleteBtn").addEventListener("click", () => {
    const id = state.currentVideoId;
    if (id) askConfirm("Delete Video", "Delete this video?", () => deleteVideo(id));
  });
  $("captureQualitySelect").addEventListener("change", async (e) => {
    try {
      await api("/api/scanner/resolution", { method: "POST", body: { quality: e.target.value } });
      state.streamActive = false; // the live view is rebuilt at the new resolution
      showToast(`Scanner ${e.target.value}: live view and capture use the same setup.`);
      refreshStatus();
    } catch (err) {
      showToast(err.message, "err");
      refreshStatus();
    }
  });

  $("refocusBtn").addEventListener("click", async () => {
    const btn = $("refocusBtn");
    btn.disabled = true;
    try {
      const res = await api("/api/refocus", { method: "POST" });
      showToast(res.ok ? `Focused (lens ${res.lens_position}).` : "Autofocus completed.");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  $("rotateBtn").addEventListener("click", async () => {
    try {
      const res = await api("/api/rotate", { method: "POST" });
      $("rotLabel").textContent = res.rotation;
      showToast(`Rotated to ${res.rotation} deg.`);
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  $("captureBtn").addEventListener("click", doCapture);
  $("playerCaptureBtn").addEventListener("click", () => (state.mode === "camera" ? doSnapshot() : doCapture()));

  $("selectAllBtn").addEventListener("click", () => {
    if (state.selectedIds.size === state.images.length && state.images.length > 0) {
      state.selectedIds.clear();
    } else {
      state.images.forEach((im) => state.selectedIds.add(im.id));
    }
    renderGallery();
  });

  $("deleteSelectedBtn").addEventListener("click", () => {
    const ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    askConfirm("Delete Selected Scans", `Permanently delete ${ids.length} selected scan(s)?`, () => deleteIds(ids));
  });

  if ($("shutdownBtn")) $("shutdownBtn").addEventListener("click", triggerShutdown);
  if ($("settingsShutdownBtn")) $("settingsShutdownBtn").addEventListener("click", triggerShutdown);

  if ($("rebootBtn")) {
    $("rebootBtn").addEventListener("click", () => {
      askConfirm("Reboot Raspberry Pi", "Reboot the device now? Connection will return in about 30-60 seconds.", async () => {
        try {
          const res = await api("/api/system/reboot", { method: "POST" });
          showToast(res.message, "warn", 5000);
          showPowerOverlay("reboot");
        } catch (err) {
          showToast(err.message, "err", 7000);
        }
      });
    });
  }

  $("autoShutdownCancelBtn").addEventListener("click", async () => {
    try {
      await api("/api/system/auto-shutdown/cancel", { method: "POST" });
      $("autoShutdownBanner").classList.add("hidden");
      showToast("Automatic shutdown cancelled.");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // Settings Modal & Tabs
  function openSettings(tabId = "tabSystem") {
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabId);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === tabId);
    });
    openModal("settingsModal");
    if (tabId === "tabUsers") loadUsers();
    if (tabId === "tabNetwork") loadNetwork();
    if (tabId === "tabSystem") refreshStatus();
  }

  $("openSettingsBtn").addEventListener("click", () => openSettings("tabSystem"));
  if ($("bannerChangePwBtn")) {
    $("bannerChangePwBtn").addEventListener("click", () => openSettings("tabUsers"));
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => openSettings(btn.dataset.tab));
  });

  // Password Change
  $("pwForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/password", {
        method: "POST",
        body: {
          current_password: $("curPw").value,
          new_password: $("newPw").value,
        },
      });
      $("curPw").value = "";
      $("newPw").value = "";
      if ($("pwWarningBanner")) $("pwWarningBanner").classList.add("hidden");
      showToast("Password updated.");
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  // Admin: Add User
  if ($("addUserForm")) {
    $("addUserForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/users", {
          method: "POST",
          body: {
            username: $("newUserName").value.trim(),
            password: $("newUserPass").value,
            role: $("newUserRole").value,
          },
        });
        $("newUserName").value = "";
        $("newUserPass").value = "";
        showToast("User created.");
        loadUsers();
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  // Admin: Scanner & Sleep Settings
  if ($("scannerSettingsForm")) {
    $("scannerSettingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", {
          method: "POST",
          body: {
            sleep_timeout_sec: parseInt($("setSleepTimeout").value, 10),
            auto_prune: $("setAutoPrune").checked,
            battery_auto_shutdown: $("setBatteryShutdown").checked,
          },
        });
        showToast("Settings saved.");
        refreshStatus();
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  // Admin: Wi-Fi
  if ($("scanWifiBtn")) {
    $("scanWifiBtn").addEventListener("click", async () => {
      const btn = $("scanWifiBtn");
      btn.disabled = true;
      btn.textContent = "Scanning...";
      try {
        const res = await api("/api/wifi/scan");
        const list = $("wifiList");
        list.innerHTML = "";
        for (const n of res.networks || []) {
          const row = document.createElement("div");
          row.className = "wifi-row";
          row.innerHTML = `<span><strong>${esc(n.ssid)}</strong> ${n.active ? "(Connected)" : ""}</span><span class="muted">${esc(n.signal)}% | ${esc(n.security)}</span>`;
          row.addEventListener("click", () => {
            $("wifiSsid").value = n.ssid;
            $("wifiPass").focus();
          });
          list.appendChild(row);
        }
        if (!(res.networks || []).length) {
          list.innerHTML = '<div class="muted">No networks found.</div>';
        }
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = "Scan";
      }
    });
  }

  if ($("wifiConnectForm")) {
    $("wifiConnectForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const ssid = $("wifiSsid").value.trim();
      const password = $("wifiPass").value;
      askConfirm("Switch Wi-Fi Network", `Connect to '${ssid}'? Your browser may disconnect briefly while switching.`, async () => {
        try {
          const res = await api("/api/wifi/connect", { method: "POST", body: { ssid, password } });
          showToast(res.message + (res.ip ? ` IP: ${res.ip}` : ""), "ok", 5000);
          loadNetwork();
        } catch (err) {
          showToast(err.message, "err", 6000);
        }
      });
    });
  }

  if ($("startHotspotBtn")) {
    $("startHotspotBtn").addEventListener("click", () => {
      askConfirm("Start Setup Hotspot", "Disconnect current Wi-Fi and start the SmartScanner-Setup hotspot?", async () => {
        try {
          const res = await api("/api/wifi/hotspot", { method: "POST" });
          showToast(res.message, "warn", 6000);
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });
  }

  // Admin: Updates
  if ($("repoForm")) {
    $("repoForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/settings", { method: "POST", body: { github_repo: $("githubRepoInput").value.trim() } });
        showToast("GitHub repository saved.");
      } catch (err) {
        showToast(err.message, "err");
      }
    });
  }

  if ($("checkUpdateBtn")) {
    $("checkUpdateBtn").addEventListener("click", async () => {
      const box = $("updateStatusBox");
      const applyBtn = $("applyUpdateBtn");
      box.textContent = "Checking GitHub...";
      applyBtn.classList.add("hidden");
      try {
        const res = await api("/api/update/check");
        box.textContent = res.message + (res.latest_version ? ` (Latest: ${res.latest_version})` : "");
        if (res.update_available) {
          state.latestUpdateRef = "v" + res.latest_version;
          applyBtn.classList.remove("hidden");
        }
      } catch (err) {
        box.textContent = err.message;
      }
    });
  }

  if ($("applyUpdateBtn")) {
    $("applyUpdateBtn").addEventListener("click", () => {
      askConfirm("Apply Update", "Install the latest GitHub release and restart SmartScanner? Settings and scans are backed up automatically.", async () => {
        try {
          const res = await api("/api/update/apply", { method: "POST", body: { ref: state.latestUpdateRef } });
          showToast(res.message, "warn", 7000);
          showPowerOverlay("reboot");
          $("powerTitle").textContent = "Updating";
          $("powerText").textContent = "SmartScanner is installing the update and restarting. This page reloads automatically.";
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    });
  }

  // Modal close handlers
  document.querySelectorAll("[data-close]").forEach((el) => {
    el.addEventListener("click", () => closeModal(el.dataset.close));
  });
  $("confirmOkBtn").addEventListener("click", () => {
    const fn = state.confirmCallback;
    state.confirmCallback = null;
    closeModal("confirmModal");
    if (fn) fn();
  });

  // Boot
  loadPrefs();
  wireViewer();
  syncSidebar();
  loadInitialSettings();
  loadGallery();
  loadVideos();
  $("batteryPill").style.cursor = "pointer";
  $("batteryPill").addEventListener("click", () => openSettings("tabSystem"));
  loadVideos();
  refreshStatus();
  state.pollTimer = setInterval(refreshStatus, 4000);
})();
