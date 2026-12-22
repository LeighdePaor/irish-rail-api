(() => {
  "use strict";

  const STORAGE_KEY = "irishRailTimes:lastSearch";
  const DUBLIN_TZ = "Europe/Dublin";

  let stations = [];
  let stationsLoaded = false;
  let activeSearchController = null;
  let coldStartTimer = null;

  const form = document.getElementById("search-form");
  const fromInput = document.getElementById("from-input");
  const toInput = document.getElementById("to-input");
  const fromList = document.getElementById("from-list");
  const toList = document.getElementById("to-list");
  const fromClear = document.getElementById("from-clear");
  const toClear = document.getElementById("to-clear");
  const swapBtn = document.getElementById("swap-btn");
  const nearMeBtn = document.getElementById("near-me-btn");
  const nearMeLabel = nearMeBtn ? nearMeBtn.querySelector(".near-me-label") : null;
  const nearMeStatus = document.getElementById("near-me-status");
  const dateInput = document.getElementById("date-input");
  const fromTimeInput = document.getElementById("from-time-input");
  const toTimeInput = document.getElementById("to-time-input");
  const dayTodayBtn = document.getElementById("day-today");
  const dayTomorrowBtn = document.getElementById("day-tomorrow");
  const timePresetBtns = Array.from(document.querySelectorAll("[data-preset]"));
  const formError = document.getElementById("form-error");
  const submitBtn = document.getElementById("submit-btn");
  const statusArea = document.getElementById("status-area");
  const resultsSection = document.getElementById("results-section");
  const resultsTitle = document.getElementById("results-title");
  const resultsSubtitle = document.getElementById("results-subtitle");
  const resultsList = document.getElementById("results-list");
  const refreshBtn = document.getElementById("refresh-btn");

  const selected = {
    from: null, // Station object or null
    to: null,
  };

  function dublinNowParts(offsetDays = 0) {
    const base = new Date(Date.now() + offsetDays * 86400000);
    const fmt = new Intl.DateTimeFormat("en-GB", {
      timeZone: DUBLIN_TZ,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
    const parts = Object.fromEntries(fmt.formatToParts(base).map((p) => [p.type, p.value]));
    const hour = parts.hour === "24" ? "00" : parts.hour;
    return {
      isoDate: `${parts.year}-${parts.month}-${parts.day}`,
      hhmm: `${hour}:${parts.minute}`,
      hourNum: parseInt(hour, 10),
      minNum: parseInt(parts.minute, 10),
    };
  }

  function addHoursClamped(hourNum, minNum, addHours) {
    const total = hourNum * 60 + minNum + addHours * 60;
    const clamped = Math.min(total, 23 * 60 + 59);
    const h = String(Math.floor(clamped / 60)).padStart(2, "0");
    const m = String(clamped % 60).padStart(2, "0");
    return `${h}:${m}`;
  }

  function formatDuration(mins) {
    if (mins == null) return "";
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    if (h === 0) return `${m}m`;
    if (m === 0) return `${h}h`;
    return `${h}h ${m}m`;
  }

  function formatFriendlyDate(isoDate) {
    const today = dublinNowParts(0).isoDate;
    const tomorrow = dublinNowParts(1).isoDate;
    if (isoDate === today) return "Today";
    if (isoDate === tomorrow) return "Tomorrow";
    const [y, m, d] = isoDate.split("-").map(Number);
    const dt = new Date(Date.UTC(y, m - 1, d, 12, 0, 0));
    return new Intl.DateTimeFormat("en-IE", {
      weekday: "short",
      day: "numeric",
      month: "short",
      timeZone: "UTC",
    }).format(dt);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function updateDayChips() {
    const today = dublinNowParts(0).isoDate;
    const tomorrow = dublinNowParts(1).isoDate;
    dayTodayBtn.classList.toggle("active", dateInput.value === today);
    dayTomorrowBtn.classList.toggle("active", dateInput.value === tomorrow);
  }

  function clearTimePresetHighlight() {
    timePresetBtns.forEach((b) => b.classList.remove("active"));
  }

  function applyTimePreset(preset) {
    clearTimePresetHighlight();
    const btn = timePresetBtns.find((b) => b.dataset.preset === preset);
    if (btn) btn.classList.add("active");

    if (preset === "now3h") {
      const now = dublinNowParts(0);
      fromTimeInput.value = now.hhmm;
      toTimeInput.value = addHoursClamped(now.hourNum, now.minNum, 3);
    } else if (preset === "morning") {
      fromTimeInput.value = "06:00";
      toTimeInput.value = "11:00";
    } else if (preset === "evening") {
      fromTimeInput.value = "16:30";
      toTimeInput.value = "21:30";
    } else if (preset === "allday") {
      fromTimeInput.value = "00:00";
      toTimeInput.value = "23:59";
    }
  }

  function filterStations(query) {
    const q = (query || "").trim().toLowerCase();
    if (!q) return stations.slice(0, 30);
    const scored = [];
    for (const st of stations) {
      const code = st.code.toLowerCase();
      const name = st.name.toLowerCase();
      const alias = (st.alias || "").toLowerCase();
      let score = 0;
      if (code === q || name === q || alias === q) score = 100;
      else if (code.startsWith(q) || name.startsWith(q) || alias.startsWith(q)) score = 70;
      else if (name.includes(q) || alias.includes(q) || code.includes(q)) score = 40;
      if (score > 0) scored.push({ st, score });
    }
    scored.sort((a, b) => b.score - a.score || a.st.name.localeCompare(b.st.name));
    return scored.slice(0, 30).map((x) => x.st);
  }

  function findStationByQuery(query) {
    const q = (query || "").trim().toLowerCase();
    if (!q) return null;
    return (
      stations.find((s) => s.code.toLowerCase() === q) ||
      stations.find((s) => s.name.toLowerCase() === q) ||
      stations.find((s) => (s.alias || "").toLowerCase() === q) ||
      null
    );
  }

  function setupCombobox(key, input, listEl, clearBtn) {
    let items = [];
    let activeIdx = -1;

    function syncClearBtn() {
      clearBtn.hidden = input.value.trim().length === 0;
    }

    function close() {
      listEl.hidden = true;
      input.setAttribute("aria-expanded", "false");
      activeIdx = -1;
    }

    function selectStation(st) {
      selected[key] = st;
      input.value = st ? `${st.name} (${st.code})` : "";
      syncClearBtn();
      close();
    }

    function renderList() {
      items = filterStations(input.value);
      activeIdx = items.length > 0 ? 0 : -1;
      if (!stationsLoaded) {
        listEl.innerHTML = '<li class="dropdown-empty">Loading stations…</li>';
      } else if (items.length === 0) {
        listEl.innerHTML = '<li class="dropdown-empty">No matching stations</li>';
      } else {
        listEl.innerHTML = items
          .map((st, idx) => {
            const aliasHtml = st.alias
              ? `<span class="dropdown-alias">${escapeHtml(st.alias)}</span>`
              : "";
            return `<li class="dropdown-item" role="option" data-idx="${idx}" aria-selected="${idx === activeIdx}">
              <span class="dropdown-main">
                <span class="dropdown-name">${escapeHtml(st.name)}</span>
                ${aliasHtml}
              </span>
              <span class="dropdown-code">${escapeHtml(st.code)}</span>
            </li>`;
          })
          .join("");
      }
      listEl.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }

    function highlight(idx) {
      const nodes = listEl.querySelectorAll(".dropdown-item");
      nodes.forEach((n, i) => n.setAttribute("aria-selected", String(i === idx)));
      if (nodes[idx]) nodes[idx].scrollIntoView({ block: "nearest" });
    }

    input.addEventListener("focus", () => {
      if (selected[key]) {
        input.select();
      }
      renderList();
    });

    input.addEventListener("input", () => {
      selected[key] = null;
      syncClearBtn();
      renderList();
    });

    input.addEventListener("keydown", (e) => {
      if (listEl.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        renderList();
        return;
      }
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (items.length > 0) {
          activeIdx = (activeIdx + 1) % items.length;
          highlight(activeIdx);
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (items.length > 0) {
          activeIdx = (activeIdx - 1 + items.length) % items.length;
          highlight(activeIdx);
        }
      } else if (e.key === "Enter" && !listEl.hidden && activeIdx >= 0 && items[activeIdx]) {
        e.preventDefault();
        selectStation(items[activeIdx]);
      } else if (e.key === "Escape") {
        close();
      }
    });

    listEl.addEventListener("mousedown", (e) => {
      // Prevent input blur before click registers
      e.preventDefault();
    });

    listEl.addEventListener("click", (e) => {
      const item = e.target.closest(".dropdown-item");
      if (!item) return;
      const idx = Number(item.dataset.idx);
      if (items[idx]) selectStation(items[idx]);
    });

    input.addEventListener("blur", () => {
      setTimeout(close, 120);
    });

    clearBtn.addEventListener("click", () => {
      selectStation(null);
      input.focus();
    });

    return { selectStation, syncClearBtn, close };
  }

  const fromBox = setupCombobox("from", fromInput, fromList, fromClear);
  const toBox = setupCombobox("to", toInput, toList, toClear);

  function extractQueryValue(key, input) {
    if (selected[key]) return selected[key].code;
    const raw = input.value.trim();
    if (!raw) return "";
    // If input looks like "Dublin Connolly (CNLLY)", extract CNLLY
    const paren = raw.match(/\(([A-Za-z0-9]{3,6})\)$/);
    if (paren) return paren[1].toUpperCase();
    const matched = findStationByQuery(raw);
    if (matched) return matched.code;
    return raw;
  }

  function showFormError(msg) {
    if (!msg) {
      formError.hidden = true;
      formError.textContent = "";
      return;
    }
    formError.textContent = msg;
    formError.hidden = false;
  }

  function showLoading(label) {
    resultsSection.hidden = true;
    statusArea.hidden = false;
    statusArea.innerHTML = `
      <div class="card status-card">
        <div class="spinner" aria-hidden="true"></div>
        <p class="status-title">${escapeHtml(label)}</p>
        <p id="cold-start-note" class="cold-start-note" hidden>
          Waking up the free server — first load can take ~30 seconds…
        </p>
      </div>
    `;
    clearTimeout(coldStartTimer);
    coldStartTimer = setTimeout(() => {
      const el = document.getElementById("cold-start-note");
      if (el) el.hidden = false;
    }, 3000);
  }

  function hideStatus() {
    clearTimeout(coldStartTimer);
    statusArea.hidden = true;
    statusArea.innerHTML = "";
  }

  function showError(title, detail, onRetry) {
    clearTimeout(coldStartTimer);
    resultsSection.hidden = true;
    statusArea.hidden = false;
    statusArea.innerHTML = `
      <div class="card status-card error" role="alert">
        <p class="status-title">${escapeHtml(title)}</p>
        <p class="status-text">${escapeHtml(detail)}</p>
        <button type="button" class="retry-btn" id="status-retry-btn">Retry</button>
      </div>
    `;
    const btn = document.getElementById("status-retry-btn");
    if (btn && onRetry) btn.addEventListener("click", onRetry);
  }

  function showEmpty(message) {
    clearTimeout(coldStartTimer);
    statusArea.hidden = false;
    statusArea.innerHTML = `
      <div class="card status-card">
        <p class="status-title">No direct trains found</p>
        <p class="status-text">${escapeHtml(message)}</p>
      </div>
    `;
  }

  function renderTrainCard(item, hasDestination) {
    const depTime = escapeHtml(item.departure_time_display);
    const arrTime = item.arrival_time_display ? escapeHtml(item.arrival_time_display) : null;
    const dur = formatDuration(item.duration_mins);

    let timesHtml = `<span class="time-main">${depTime}</span>`;
    if (hasDestination && arrTime) {
      timesHtml += `<span class="time-arrow" aria-hidden="true">→</span><span class="time-main">${arrTime}</span>`;
      if (dur) timesHtml += `<span class="duration-pill">${escapeHtml(dur)}</span>`;
    }
    if (item.is_next_day) {
      timesHtml += '<span class="next-day-pill">+1d</span>';
    }

    let statusBadgeHtml = "";
    const liveNotes = [];
    if (item.realtime) {
      const isLate = typeof item.late_mins === "number" && item.late_mins > 0;
      const badgeClass = isLate ? "late" : "live";
      let badgeText = "Live";
      if (typeof item.due_in_mins === "number") {
        badgeText = item.due_in_mins <= 0 ? "Live · Due now" : `Live · Due in ${item.due_in_mins}m`;
      }
      statusBadgeHtml = `<span class="status-badge ${badgeClass}"><span class="live-dot" aria-hidden="true"></span>${escapeHtml(badgeText)}</span>`;

      if (isLate) {
        const exp = item.expected_departure ? ` (exp ${item.expected_departure})` : "";
        liveNotes.push(`+${item.late_mins} min late${exp}`);
      } else if (typeof item.late_mins === "number" && item.late_mins === 0) {
        liveNotes.push("On time");
      }
      if (item.last_location) {
        liveNotes.push(item.last_location);
      } else if (item.status && item.status !== "No Information") {
        liveNotes.push(item.status);
      }
    } else {
      statusBadgeHtml = '<span class="status-badge scheduled">Scheduled</span>';
    }

    const routeLabel = item.route_short_name || item.route_name || "Rail";
    const codeHtml = item.train_code
      ? `<span class="code-badge">${escapeHtml(item.train_code)}</span>`
      : "";

    const headsignText = hasDestination
      ? (item.headsign ? `Towards ${item.headsign}` : item.route_name || "")
      : (item.headsign ? `→ ${item.headsign}` : item.destination_stop_name || "");

    const liveDetailHtml = liveNotes.length
      ? `<div class="train-live-detail">${escapeHtml(liveNotes.join(" · "))}</div>`
      : "";

    return `
      <article class="card train-card">
        <div class="train-top">
          <div class="train-times">${timesHtml}</div>
          ${statusBadgeHtml}
        </div>
        <div class="badge-row">
          <span class="route-badge">${escapeHtml(routeLabel)}</span>
          ${codeHtml}
        </div>
        <div class="train-meta">
          ${headsignText ? `<div class="train-headsign">${escapeHtml(headsignText)}</div>` : ""}
          ${liveDetailHtml}
        </div>
      </article>
    `;
  }

  function saveState(params) {
    const url = new URL(window.location.href);
    ["from", "to", "date", "from_time", "to_time"].forEach((k) => {
      if (params[k]) url.searchParams.set(k, params[k]);
      else url.searchParams.delete(k);
    });
    window.history.replaceState({}, "", url.toString());
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(params));
    } catch (_) {
      // ignore storage quota / private mode
    }
  }

  function loadInitialState() {
    const urlParams = new URLSearchParams(window.location.search);
    if (urlParams.get("from")) {
      return {
        from: urlParams.get("from") || "",
        to: urlParams.get("to") || "",
        date: urlParams.get("date") || "",
        from_time: urlParams.get("from_time") || "",
        to_time: urlParams.get("to_time") || "",
        autoSearch: true,
      };
    }
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      if (saved && saved.from) {
        return {
          from: saved.from || "",
          to: saved.to || "",
          date: "", // always refresh to today on return visit
          from_time: "",
          to_time: "",
          autoSearch: true,
        };
      }
    } catch (_) {
      // ignore
    }
    return { from: "", to: "", date: "", from_time: "", to_time: "", autoSearch: false };
  }

  async function runSearch() {
    showFormError("");
    const fromVal = extractQueryValue("from", fromInput);
    const toVal = extractQueryValue("to", toInput);
    const dateVal = dateInput.value || dublinNowParts(0).isoDate;
    const fromTimeVal = fromTimeInput.value;
    const toTimeVal = toTimeInput.value;

    if (!fromVal) {
      showFormError("Please choose a starting station.");
      fromInput.focus();
      return;
    }
    if (toVal && fromVal.toUpperCase() === toVal.toUpperCase()) {
      showFormError("Starting and destination stations must be different.");
      toInput.focus();
      return;
    }
    if (fromTimeVal && toTimeVal && fromTimeVal > toTimeVal) {
      showFormError("Start time must be earlier than end time.");
      fromTimeInput.focus();
      return;
    }

    const state = {
      from: fromVal,
      to: toVal,
      date: dateVal,
      from_time: fromTimeVal,
      to_time: toTimeVal,
    };
    saveState(state);

    if (activeSearchController) activeSearchController.abort();
    activeSearchController = new AbortController();

    const qs = new URLSearchParams();
    qs.set("from", fromVal);
    if (toVal) qs.set("to", toVal);
    if (dateVal) qs.set("date", dateVal);
    if (fromTimeVal) qs.set("from_time", fromTimeVal);
    if (toTimeVal) qs.set("to_time", toTimeVal);

    submitBtn.disabled = true;
    showLoading("Finding trains…");

    try {
      const resp = await fetch(`/journeys?${qs.toString()}`, {
        signal: activeSearchController.signal,
        headers: { Accept: "application/json" },
      });
      const payload = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        const msg = payload.detail || `Request failed (HTTP ${resp.status})`;
        showError("Could not load trains", msg, runSearch);
        return;
      }

      hideStatus();
      const origName = payload.origin_station?.name || fromVal;
      const destName = payload.destination_station?.name || null;
      const hasDest = Boolean(destName);

      resultsTitle.textContent = hasDest ? `${origName} → ${destName}` : `Departures from ${origName}`;

      const windowLabel =
        fromTimeVal && toTimeVal
          ? `${fromTimeVal}–${toTimeVal}`
          : fromTimeVal
          ? `from ${fromTimeVal}`
          : toTimeVal
          ? `until ${toTimeVal}`
          : "All day";
      const count = payload.data.length;
      const liveCount = payload.data.filter((d) => d.realtime).length;
      const liveSuffix = liveCount > 0 ? ` · ${liveCount} live` : "";
      resultsSubtitle.textContent = `${formatFriendlyDate(payload.date)} (${payload.date}) · ${windowLabel} · ${count} train${count === 1 ? "" : "s"}${liveSuffix}`;

      resultsSection.hidden = false;
      if (count === 0) {
        resultsList.innerHTML = "";
        showEmpty(
          `No direct trains matched between ${windowLabel} on ${payload.date}. Try widening the time window or tapping "All day".`
        );
      } else {
        resultsList.innerHTML = payload.data.map((item) => renderTrainCard(item, hasDest)).join("");
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      showError(
        "Connection error",
        "Unable to reach the Irish Rail API right now. Please try again.",
        runSearch
      );
    } finally {
      submitBtn.disabled = false;
    }
  }

  async function loadStations(initial) {
    try {
      const resp = await fetch("/stations", { headers: { Accept: "application/json" } });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      stations = Array.isArray(payload.data) ? payload.data : [];
      stationsLoaded = true;

      if (initial.from) {
        const st = findStationByQuery(initial.from);
        if (st) fromBox.selectStation(st);
        else {
          fromInput.value = initial.from;
          fromBox.syncClearBtn();
        }
      }
      if (initial.to) {
        const st = findStationByQuery(initial.to);
        if (st) toBox.selectStation(st);
        else {
          toInput.value = initial.to;
          toBox.syncClearBtn();
        }
      }
      if (initial.autoSearch && initial.from) {
        runSearch();
      }
    } catch (_) {
      stationsLoaded = false;
      if (initial.autoSearch && initial.from) {
        fromInput.value = initial.from;
        fromBox.syncClearBtn();
        if (initial.to) {
          toInput.value = initial.to;
          toBox.syncClearBtn();
        }
        runSearch();
      }
    }
  }

  function haversineKm(lat1, lon1, lat2, lon2) {
    const R = 6371;
    const toRad = (deg) => (deg * Math.PI) / 180;
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a =
      Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  }

  function isValidStationCoord(lat, lon) {
    return (
      typeof lat === "number" &&
      typeof lon === "number" &&
      Number.isFinite(lat) &&
      Number.isFinite(lon) &&
      !(lat === 0 && lon === 0) &&
      lat >= 50 &&
      lat <= 56 &&
      lon >= -11 &&
      lon <= -4.5
    );
  }

  function findNearestStation(userLat, userLon) {
    let best = null;
    let bestDist = Infinity;
    for (const st of stations) {
      if (!isValidStationCoord(st.latitude, st.longitude)) continue;
      const d = haversineKm(userLat, userLon, st.latitude, st.longitude);
      if (d < bestDist) {
        bestDist = d;
        best = st;
      }
    }
    return best ? { station: best, distanceKm: bestDist } : null;
  }

  function formatDistance(km) {
    if (km < 1) {
      return `${Math.max(10, Math.round(km * 1000))} m`;
    }
    return `${km.toFixed(1)} km`;
  }

  function setNearMeStatus(message, isError = false) {
    if (!nearMeStatus) return;
    if (!message) {
      nearMeStatus.hidden = true;
      nearMeStatus.textContent = "";
      nearMeStatus.classList.remove("is-error");
      return;
    }
    nearMeStatus.textContent = message;
    nearMeStatus.classList.toggle("is-error", Boolean(isError));
    nearMeStatus.hidden = false;
  }

  function setNearMeLoading(loading) {
    if (!nearMeBtn) return;
    nearMeBtn.disabled = loading;
    nearMeBtn.setAttribute("aria-busy", String(loading));
    if (nearMeLabel) {
      nearMeLabel.textContent = loading ? "Locating…" : "Near me";
    }
  }

  function syncFromState(stationCode) {
    const params = {
      from: stationCode,
      to: extractQueryValue("to", toInput),
      date: dateInput.value || dublinNowParts(0).isoDate,
      from_time: fromTimeInput.value,
      to_time: toTimeInput.value,
    };
    saveState(params);
  }

  async function handleNearMeClick() {
    if (!navigator.geolocation) {
      setNearMeStatus("Location isn't supported by this browser.", true);
      return;
    }
    if (!stationsLoaded || stations.length === 0) {
      setNearMeLoading(true);
      setNearMeStatus("Loading stations…");
      await loadStations({});
      if (!stationsLoaded || stations.length === 0) {
        setNearMeLoading(false);
        setNearMeStatus("Couldn't load stations yet. Please try again.", true);
        return;
      }
    }

    setNearMeLoading(true);
    setNearMeStatus("Finding nearest station…");

    navigator.geolocation.getCurrentPosition(
      (pos) => {
        setNearMeLoading(false);
        const nearest = findNearestStation(pos.coords.latitude, pos.coords.longitude);
        if (!nearest) {
          setNearMeStatus("No nearby stations found with valid coordinates.", true);
          return;
        }
        fromBox.selectStation(nearest.station);
        setNearMeStatus(`Nearest: ${nearest.station.name} (${formatDistance(nearest.distanceKm)})`);
        syncFromState(nearest.station.code);
      },
      (err) => {
        setNearMeLoading(false);
        if (err && err.code === 1) {
          setNearMeStatus("Location permission denied. Type a station name instead.", true);
        } else if (err && err.code === 3) {
          setNearMeStatus("Location request timed out. Please try again.", true);
        } else {
          setNearMeStatus("Couldn't determine your location right now.", true);
        }
      },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 60000 }
    );
  }

  // Wire up controls
  if (nearMeBtn) {
    nearMeBtn.addEventListener("click", handleNearMeClick);
  }
  fromInput.addEventListener("input", () => setNearMeStatus(""));
  fromClear.addEventListener("click", () => setNearMeStatus(""));
  dayTodayBtn.addEventListener("click", () => {
    dateInput.value = dublinNowParts(0).isoDate;
    updateDayChips();
  });

  dayTomorrowBtn.addEventListener("click", () => {
    dateInput.value = dublinNowParts(1).isoDate;
    updateDayChips();
  });

  dateInput.addEventListener("change", updateDayChips);

  timePresetBtns.forEach((btn) => {
    btn.addEventListener("click", () => applyTimePreset(btn.dataset.preset));
  });

  fromTimeInput.addEventListener("input", clearTimePresetHighlight);
  toTimeInput.addEventListener("input", clearTimePresetHighlight);

  swapBtn.addEventListener("click", () => {
    const prevFromSel = selected.from;
    const prevToSel = selected.to;
    const prevFromVal = fromInput.value;
    const prevToVal = toInput.value;

    selected.from = prevToSel;
    selected.to = prevFromSel;
    fromInput.value = prevToVal;
    toInput.value = prevFromVal;
    fromBox.syncClearBtn();
    toBox.syncClearBtn();
  });

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    runSearch();
  });

  refreshBtn.addEventListener("click", runSearch);

  // Initialize form defaults
  const initial = loadInitialState();
  dateInput.value = initial.date || dublinNowParts(0).isoDate;
  updateDayChips();

  if (initial.from_time || initial.to_time) {
    fromTimeInput.value = initial.from_time;
    toTimeInput.value = initial.to_time;
  } else {
    applyTimePreset("now3h");
  }

  loadStations(initial);
})();
