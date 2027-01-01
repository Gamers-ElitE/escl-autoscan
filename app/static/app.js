(() => {
  "use strict";

  const POLL_FAST_MS = 1000;
  const POLL_IDLE_MS = 4000;
  const POLL_OFFLINE_MS = 10000;

  let pollTimer = null;
  let toastTimer = null;
  let busyRequest = false;
  let lastNextPollMs = POLL_IDLE_MS;

  const $ = (id) => document.getElementById(id);

  const els = {
    printerModel: $("printer-model"),
    printerUrl: $("printer-url"),
    onlineBadge: $("online-badge"),
    btnRefresh: $("btn-refresh"),
    printerState: $("printer-state"),
    adfState: $("adf-state"),
    pollingInfo: $("polling-info"),
    printerError: $("printer-error"),
    lastScanTime: $("last-scan-time"),
    lastScanBody: $("last-scan-body"),
    activityBanner: $("activity-banner"),
    activitySpinner: $("activity-spinner"),
    activityText: $("activity-text"),
    btnCancelScan: $("btn-cancel-scan"),
    toggleAutoscan: $("toggle-autoscan"),
    toggleAutoduplex: $("toggle-autoduplex"),
    autoDuplexRow: $("auto-duplex-row"),
    toggleDeskew: $("toggle-deskew"),
    duplexPauseNote: $("duplex-pause-note"),
    autoDuplexWaitNote: $("auto-duplex-wait-note"),
    quietActiveNote: $("quiet-active-note"),
    toggleQuiet: $("toggle-quiet"),
    quietTimeRow: $("quiet-time-row"),
    quietStart: $("quiet-start"),
    quietEnd: $("quiet-end"),
    dpiGroup: $("dpi-group"),
    colorGroup: $("color-group"),
    btnAdfManual: $("btn-adf-manual"),
    duplexBadge: $("duplex-badge"),
    duplexIdleActions: $("duplex-idle-actions"),
    duplexActiveActions: $("duplex-active-actions"),
    duplexStepText: $("duplex-step-text"),
    btnDuplexStart: $("btn-duplex-start"),
    btnDuplexFinish: $("btn-duplex-finish"),
    btnDuplexSendFronts: $("btn-duplex-send-fronts"),
    btnDuplexCancel: $("btn-duplex-cancel"),
    platenBadge: $("platen-badge"),
    platenIdleActions: $("platen-idle-actions"),
    platenActiveActions: $("platen-active-actions"),
    btnPlatenScan: $("btn-platen-scan"),
    btnPlatenMore: $("btn-platen-more"),
    btnPlatenSend: $("btn-platen-send"),
    btnPlatenRemove: $("btn-platen-remove"),
    btnPlatenCancel: $("btn-platen-cancel"),
    deliveryLabel: $("delivery-label"),
    deliveryTarget: $("delivery-target"),
    toast: $("toast"),
  };

  function showToast(message, type = "ok") {
    els.toast.textContent = message;
    els.toast.className = `toast ${type === "error" ? "toast-error" : "toast-ok"}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.classList.add("hidden");
    }, 4500);
  }

  function formatPrinterState(state) {
    const map = {
      Idle: "Bereit (Idle)",
      Processing: "Aktiv (Processing)",
      Stopped: "Gestoppt",
      Offline: "Offline",
      Unknown: "Unbekannt",
    };
    return map[state] || state;
  }

  function formatAdfState(adfState) {
    const map = {
      ScannerAdfEmpty: "Leer",
      ScannerAdfLoaded: "Papier eingelegt",
      ScannerAdfJam: "Papierstau",
      ScannerAdfDoorOpen: "Klappe offen",
      ScannerAdfMultipickDetected: "Mehrfacheinzug",
      Unknown: "Unbekannt",
    };
    return map[adfState] || adfState;
  }

  function formatPollingInfo(activity, settings) {
    const sec = activity.next_poll_seconds;
    const secText = sec !== null && sec !== undefined ? `${sec}s` : "pausiert";
    switch (activity.polling_mode) {
      case "debounce":
        return `Polling: Schnellmodus (Debounce aktiv, ${secText})`;
      case "offline_backoff":
        return `Polling: Offline-Backoff (nächster Versuch in ${secText})`;
      case "ui_only":
        return `Polling: Nur bei geöffneter Web-UI (${secText})`;
      case "paused_autoscan_off":
        return "Polling: Pausiert (Auto-Scan aus)";
      case "paused_quiet_hours":
        return `Polling: Pausiert (Nachtruhe bis ${settings.quiet_hours_end} Uhr)`;
      default:
        return `Polling: Aktiv (alle ${settings.poll_interval}s)`;
    }
  }

  function formatTime(iso) {
    if (!iso) return "–";
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso;
    return dt.toLocaleString("de-DE", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function computeUiPollInterval(state) {
    const { printer, activity } = state;
    if (activity.is_scanning || (activity.debounce_remaining !== null && activity.debounce_remaining !== undefined)) {
      return POLL_FAST_MS;
    }
    if (!printer.online) {
      return POLL_OFFLINE_MS;
    }
    return POLL_IDLE_MS;
  }

  function renderState(state) {
    const { printer, settings, activity, duplex, platen, last_scan } = state;
    lastNextPollMs = computeUiPollInterval(state);

    // Header
    els.printerModel.textContent = printer.model || "HP OfficeJet 8010";
    els.printerUrl.textContent = printer.url;
    els.onlineBadge.textContent = printer.online ? "Online" : "Offline";
    els.onlineBadge.className = `badge ${printer.online ? "badge-ok" : "badge-error"}`;

    // Status
    els.printerState.textContent = formatPrinterState(printer.state);
    els.printerState.className = "value";
    if (!printer.online) els.printerState.classList.add("state-offline");
    else if (printer.state === "Processing") els.printerState.classList.add("state-busy");

    els.adfState.textContent = formatAdfState(printer.adf_state);
    els.adfState.className = "value";
    if (printer.adf_state === "ScannerAdfLoaded") els.adfState.classList.add("adf-loaded");

    els.pollingInfo.textContent = formatPollingInfo(activity, settings);

    if (printer.error) {
      els.printerError.textContent = printer.error;
      els.printerError.classList.remove("hidden");
    } else {
      els.printerError.classList.add("hidden");
    }

    // Activity banner
    if (activity.is_scanning) {
      const pageSuffix = activity.pages_scanned > 0 ? ` (${activity.pages_scanned} Seite(n))` : "";
      els.activityText.textContent = `${activity.operation || "Scan läuft"}…${pageSuffix}`;
      els.activitySpinner.classList.remove("hidden");
      els.btnCancelScan.classList.remove("hidden");
      els.activityBanner.classList.remove("hidden");
    } else if (activity.debounce_remaining !== null && activity.debounce_remaining !== undefined) {
      const sec = activity.debounce_remaining.toFixed(1).replace(".", ",");
      if (settings.auto_duplex_enabled) {
        const label = duplex.active
          ? `Rückseiten erkannt – Auto-Duplex startet in ${sec} s…`
          : `Vorderseiten erkannt – Auto-Duplex startet in ${sec} s…`;
        els.activityText.textContent = label;
      } else {
        els.activityText.textContent = `Papier erkannt – Auto-Scan startet in ${sec} s…`;
      }
      els.activitySpinner.classList.remove("hidden");
      els.btnCancelScan.classList.add("hidden");
      els.activityBanner.classList.remove("hidden");
    } else {
      els.activityBanner.classList.add("hidden");
    }

    // Last scan
    if (last_scan) {
      els.lastScanTime.textContent = formatTime(last_scan.timestamp);
      els.lastScanBody.replaceChildren();
      const badge = document.createElement("span");
      badge.className = `badge ${last_scan.status === "ok" ? "badge-ok" : "badge-error"}`;
      badge.textContent = last_scan.source;
      const msg = document.createElement("span");
      msg.textContent = last_scan.message;
      els.lastScanBody.append(badge, msg);
    } else {
      els.lastScanTime.textContent = "–";
    }

    // Settings
    els.toggleAutoscan.checked = Boolean(settings.auto_scan_enabled);
    els.toggleAutoduplex.checked = Boolean(settings.auto_duplex_enabled);
    els.autoDuplexRow.classList.toggle("disabled-row", !settings.auto_scan_enabled);
    els.toggleDeskew.checked = Boolean(settings.auto_deskew);
    els.duplexPauseNote.classList.toggle("hidden", !activity.auto_scan_paused_for_duplex);
    els.autoDuplexWaitNote.classList.toggle("hidden", !activity.auto_duplex_waiting_backs);
    if (activity.auto_duplex_waiting_backs) {
      els.autoDuplexWaitNote.textContent =
        `Auto-Duplex aktiv: ${duplex.front_pages} Vorderseite(n) gespeichert – gewendeten Stapel einlegen, Rückseiten starten automatisch.`;
    }
    els.quietActiveNote.classList.toggle("hidden", !activity.quiet_hours_active);
    if (activity.quiet_hours_active) {
      els.quietActiveNote.textContent =
        `Nachtruhe aktiv (${settings.quiet_hours_start}–${settings.quiet_hours_end} Uhr) – Auto-Scan pausiert.`;
    }
    els.deliveryLabel.textContent =
      settings.delivery_mode === "paperless_api" ? "Ausgabe (Paperless-API):" : "Ausgabe (Ordner):";
    els.deliveryTarget.textContent = settings.delivery_target || settings.consume_dir;

    // Quiet Hours controls (avoid overwriting time inputs while user is editing them)
    els.toggleQuiet.checked = Boolean(settings.quiet_hours_enabled);
    els.quietTimeRow.classList.toggle("disabled-row", !settings.quiet_hours_enabled);
    if (document.activeElement !== els.quietStart) {
      els.quietStart.value = settings.quiet_hours_start;
    }
    if (document.activeElement !== els.quietEnd) {
      els.quietEnd.value = settings.quiet_hours_end;
    }

    els.dpiGroup.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.dpi) === settings.dpi);
    });
    els.colorGroup.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.color === settings.color_mode);
    });

    // Duplex workflow
    if (duplex.active) {
      els.duplexBadge.textContent = `${duplex.front_pages} Vorderseite(n)`;
      els.duplexBadge.classList.remove("hidden");
      els.duplexIdleActions.classList.add("hidden");
      els.duplexActiveActions.classList.remove("hidden");
      els.duplexStepText.textContent = activity.auto_duplex_waiting_backs
        ? `${duplex.front_pages} Vorderseite(n) gespeichert. Gewendeten Stapel einlegen – Auto-Duplex startet automatisch (oder Button tippen).`
        : `${duplex.front_pages} Vorderseite(n) zwischengespeichert. Stapel umdrehen, erneut in den Einzug legen und Rückseiten scannen.`;
    } else {
      els.duplexBadge.classList.add("hidden");
      els.duplexIdleActions.classList.remove("hidden");
      els.duplexActiveActions.classList.add("hidden");
    }

    // Platen workflow
    if (platen.active) {
      els.platenBadge.textContent = `${platen.pages} Seite(n)`;
      els.platenBadge.classList.remove("hidden");
      els.platenIdleActions.classList.add("hidden");
      els.platenActiveActions.classList.remove("hidden");
    } else {
      els.platenBadge.classList.add("hidden");
      els.platenIdleActions.classList.remove("hidden");
      els.platenActiveActions.classList.add("hidden");
    }

    // Disable scan buttons while busy or offline (Refresh stays enabled!)
    const disableScan = activity.is_scanning || busyRequest || !printer.online;
    els.btnRefresh.disabled = activity.is_scanning || busyRequest;
    els.btnAdfManual.disabled = disableScan;
    els.btnDuplexStart.disabled = disableScan;
    els.btnDuplexFinish.disabled = disableScan;
    els.btnPlatenScan.disabled = disableScan;
    els.btnPlatenMore.disabled = disableScan;
    els.btnPlatenSend.disabled = activity.is_scanning || busyRequest;
    els.btnPlatenRemove.disabled = activity.is_scanning || busyRequest;
    els.btnPlatenCancel.disabled = activity.is_scanning || busyRequest;
    els.btnDuplexSendFronts.disabled = activity.is_scanning || busyRequest;
    els.btnDuplexCancel.disabled = activity.is_scanning || busyRequest;
  }

  async function apiRequest(url, options = {}) {
    const resp = await fetch(url, {
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "fetch",
      },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Fehler (HTTP ${resp.status})`);
    }
    return data;
  }

  function scheduleNextPoll(delayMs = lastNextPollMs) {
    clearTimeout(pollTimer);
    if (document.hidden) {
      return;
    }
    pollTimer = setTimeout(pollStatus, delayMs);
  }

  async function pollStatus() {
    if (document.hidden) {
      return;
    }
    try {
      const state = await apiRequest("/api/status");
      renderState(state);
    } catch {
      lastNextPollMs = POLL_OFFLINE_MS;
    } finally {
      scheduleNextPoll(lastNextPollMs);
    }
  }

  async function saveSettings(patch, toastMsg = null) {
    try {
      const state = await apiRequest("/api/settings", {
        method: "POST",
        body: JSON.stringify(patch),
      });
      renderState(state);
      scheduleNextPoll(lastNextPollMs);
      if (toastMsg) {
        showToast(toastMsg);
      }
    } catch (err) {
      showToast(err.message, "error");
      await pollStatus();
    }
  }

  async function runAction(url, { body = null, successMessage = null } = {}) {
    busyRequest = true;
    try {
      const data = await apiRequest(url, {
        method: "POST",
        body: body ? JSON.stringify(body) : undefined,
      });
      if (data.state) {
        renderState(data.state);
      } else if (data.printer) {
        renderState(data);
      }
      if (data.result && data.result.message) {
        showToast(data.result.message, "ok");
      } else if (successMessage) {
        showToast(successMessage, "ok");
      }
    } catch (err) {
      showToast(err.message || "Aktion fehlgeschlagen.", "error");
    } finally {
      busyRequest = false;
      await pollStatus();
    }
  }

  // Page Visibility API: pause polling in background tabs, resume immediately on return
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearTimeout(pollTimer);
    } else {
      pollStatus();
    }
  });

  // Refresh button
  els.btnRefresh.addEventListener("click", () =>
    runAction("/api/refresh", { successMessage: "Druckerstatus aktualisiert." })
  );

  // Settings listeners
  els.toggleAutoscan.addEventListener("change", () => {
    const enabled = els.toggleAutoscan.checked;
    saveSettings(
      { auto_scan_enabled: enabled },
      enabled ? "Auto-Scan aktiviert." : "Auto-Scan deaktiviert (Hintergrund-Polling pausiert)."
    );
  });

  els.toggleAutoduplex.addEventListener("change", () => {
    const enabled = els.toggleAutoduplex.checked;
    saveSettings(
      { auto_duplex_enabled: enabled },
      enabled
        ? "Auto-Duplex aktiviert (1. Einlegen Vorderseiten, 2. Einlegen Rückseiten)."
        : "Auto-Duplex deaktiviert (normaler Simplex Auto-Scan)."
    );
  });

  els.toggleDeskew.addEventListener("change", () => {
    const enabled = els.toggleDeskew.checked;
    saveSettings(
      { auto_deskew: enabled },
      enabled ? "Autom. Geraderücken aktiviert." : "Autom. Geraderücken deaktiviert."
    );
  });

  els.toggleQuiet.addEventListener("change", () => {
    const enabled = els.toggleQuiet.checked;
    saveSettings(
      {
        quiet_hours_enabled: enabled,
        quiet_hours_start: els.quietStart.value,
        quiet_hours_end: els.quietEnd.value,
      },
      enabled
        ? `Nachtruhe aktiviert (${els.quietStart.value}–${els.quietEnd.value}).`
        : "Nachtruhe deaktiviert."
    );
  });

  const onQuietTimeChange = () => {
    if (!els.quietStart.value || !els.quietEnd.value) return;
    saveSettings(
      {
        quiet_hours_start: els.quietStart.value,
        quiet_hours_end: els.quietEnd.value,
      },
      `Nachtruhe-Zeitraum gespeichert (${els.quietStart.value}–${els.quietEnd.value}).`
    );
  };
  els.quietStart.addEventListener("change", onQuietTimeChange);
  els.quietEnd.addEventListener("change", onQuietTimeChange);

  els.dpiGroup.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    saveSettings({ dpi: Number(btn.dataset.dpi) });
  });

  els.colorGroup.addEventListener("click", (ev) => {
    const btn = ev.target.closest(".seg-btn");
    if (!btn) return;
    saveSettings({ color_mode: btn.dataset.color });
  });

  // Action button listeners
  els.btnAdfManual.addEventListener("click", () => runAction("/api/scan/adf"));
  els.btnCancelScan.addEventListener("click", () =>
    runAction("/api/scan/cancel", { successMessage: "Scan-Abbruch angefordert." })
  );

  els.btnDuplexStart.addEventListener("click", () =>
    runAction("/api/duplex/start", { successMessage: "Vorderseiten gescannt. Bitte Stapel umdrehen." })
  );
  els.btnDuplexFinish.addEventListener("click", () => runAction("/api/duplex/finish"));
  els.btnDuplexSendFronts.addEventListener("click", () => runAction("/api/duplex/send-fronts"));
  els.btnDuplexCancel.addEventListener("click", () =>
    runAction("/api/duplex/cancel", { successMessage: "Duplex-Sitzung verworfen." })
  );

  els.btnPlatenScan.addEventListener("click", () =>
    runAction("/api/platen/scan", { successMessage: "Flachbett-Seite gescannt." })
  );
  els.btnPlatenMore.addEventListener("click", () =>
    runAction("/api/platen/scan", { successMessage: "Weitere Flachbett-Seite gescannt." })
  );
  els.btnPlatenSend.addEventListener("click", () => runAction("/api/platen/send"));
  els.btnPlatenRemove.addEventListener("click", () =>
    runAction("/api/platen/remove-last", { successMessage: "Letzte Seite entfernt." })
  );
  els.btnPlatenCancel.addEventListener("click", () =>
    runAction("/api/platen/cancel", { successMessage: "Flachbett-Sitzung verworfen." })
  );

  // Initial sync + adaptive visibility-aware polling
  pollStatus();
})();
