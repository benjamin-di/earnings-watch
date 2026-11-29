/* Same-origin progressive enhancement for Earnings Watch. Tokens stay server-side. */
"use strict";
(() => {
  // 0. Close the Apps switcher on outside click or Escape; Cmd/Ctrl+K jumps to Filings search.
  const switcher = document.querySelector("details.suite-switch");
  const cmdTrigger = document.querySelector("a.cmd-trigger[href]");
  if (switcher) {
    document.addEventListener("click", (event) => {
      if (switcher.open && !switcher.contains(event.target)) {
        switcher.open = false;
      }
    });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && switcher?.open) {
      switcher.open = false;
      switcher.querySelector("summary")?.focus();
      return;
    }
    if (cmdTrigger && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      window.location.assign(cmdTrigger.href);
    }
  });

  const statusBanner = document.getElementById("status-banner");

  function setStatus(text, kind = "ok") {
    if (!statusBanner) return;
    statusBanner.textContent = text || "";
    statusBanner.classList.remove("ok", "error");
    statusBanner.hidden = !text;
    if (text) statusBanner.classList.add(kind);
  }

  function syncRevisions(nextRevision) {
    if (nextRevision === undefined || nextRevision === null) return;
    const value = String(nextRevision);
    for (const input of document.querySelectorAll('input[name="revision"]')) {
      input.value = value;
    }
  }

  // 1. Copy private calendar link or suite address with clear feedback.
  document.addEventListener("click", async (event) => {
    const btn = event.target.closest("button[data-copy-code]");
    if (!btn) return;
    const target = document.getElementById(btn.dataset.copyCode);
    if (!target) return;
    const text = (target.textContent || "").trim();
    if (!text) return;
    const original = btn.dataset.originalLabel || btn.textContent;
    btn.dataset.originalLabel = original;
    const copiedLabel = btn.dataset.copied || "Link copied";
    try {
      await navigator.clipboard.writeText(text);
      btn.textContent = copiedLabel;
      setTimeout(() => {
        if (btn.textContent === copiedLabel) btn.textContent = original;
      }, 2200);
    } catch (_) {
      const range = document.createRange();
      range.selectNodeContents(target);
      const sel = window.getSelection();
      sel?.removeAllRanges();
      sel?.addRange(range);
      btn.textContent = "Selected — copy manually";
    }
  });

  // 2. Instant client-side search & filter on Manage (Tracked companies) tab.
  const searchInput = document.getElementById("company-search");
  const filterGroup = document.getElementById("company-filter");
  const filterPills = filterGroup
    ? Array.from(filterGroup.querySelectorAll("[data-company-filter]"))
    : [];
  const countLabel = document.getElementById("company-count");
  const noMatch = document.getElementById("company-no-match");
  const companyRows = Array.from(document.querySelectorAll(".company-row"));
  let activeCompanyFilter = "all";

  function applyCompanyFilter() {
    const query = (searchInput?.value || "").trim().toLowerCase();
    const filter = activeCompanyFilter;
    let visible = 0;
    let holdingTotal = 0;
    let watchlistTotal = 0;
    let mutedTotal = 0;
    for (const row of companyRows) {
      const haystack = (row.dataset.search || "").toLowerCase();
      const isHolding = row.dataset.holding === "true";
      const isWatchlist = row.dataset.watchlist === "true";
      const isMuted =
        row.dataset.mutedCal === "true" || row.dataset.mutedNews === "true";
      if (isHolding) holdingTotal += 1;
      if (isWatchlist) watchlistTotal += 1;
      if (isMuted) mutedTotal += 1;
      let matchesFilter = true;
      if (filter === "holding") matchesFilter = isHolding;
      else if (filter === "watchlist") matchesFilter = isWatchlist;
      else if (filter === "muted") matchesFilter = isMuted;
      const show = matchesFilter && (!query || haystack.includes(query));
      row.hidden = !show;
      if (show) visible += 1;
    }
    if (filterGroup) {
      const totals = {
        all: companyRows.length,
        holding: holdingTotal,
        watchlist: watchlistTotal,
        muted: mutedTotal,
      };
      for (const span of filterGroup.querySelectorAll("[data-filter-count]")) {
        const key = span.dataset.filterCount;
        if (key && totals[key] !== undefined) span.textContent = String(totals[key]);
      }
    }
    if (countLabel) {
      countLabel.textContent =
        visible === companyRows.length
          ? `${visible} companies`
          : `${visible} of ${companyRows.length} companies`;
    }
    if (noMatch) noMatch.hidden = companyRows.length === 0 || visible > 0;
  }

  searchInput?.addEventListener("input", applyCompanyFilter);
  for (const pill of filterPills) {
    pill.addEventListener("click", () => {
      activeCompanyFilter = pill.dataset.companyFilter || "all";
      for (const other of filterPills) {
        if (other === pill) other.setAttribute("aria-current", "true");
        else other.removeAttribute("aria-current");
      }
      applyCompanyFilter();
    });
  }

  // 3. Progressive-enhancement async mutations serialized through a single-flight queue
  // so rapid consecutive clicks always read the latest synced revision.
  let submitQueue = Promise.resolve();

  async function runAsyncSubmit(form, submitBtn, mode) {
    const errorBox = form.querySelector(".form-error");
    if (errorBox) errorBox.textContent = "";
    try {
      const response = await fetch(form.action, {
        method: (form.method || "POST").toUpperCase(),
        body: new FormData(form),
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
      });
      const contentType = response.headers.get("content-type") || "";
      if (!contentType.includes("application/json")) {
        window.location.reload();
        return;
      }
      const data = await response.json();
      if (data.revision !== undefined) syncRevisions(data.revision);

      if (!response.ok || !data.ok) {
        const msg = data.error || "Could not save right now. Refresh and try again.";
        if (errorBox) errorBox.textContent = msg;
        setStatus(msg, "error");
        return;
      }

      if (data.message) setStatus(data.message, "ok");
      if (data.reload || mode === "reload") {
        window.location.reload();
        return;
      }

      if (mode === "toggle" && data.next_action && submitBtn) {
        form.action = `/connections/${data.next_action}`;
        const exchInput = form.querySelector('input[name="exchange"]');
        if (exchInput && data.next_exchange !== undefined) {
          exchInput.value = data.next_exchange;
        }
        const muted = Boolean(data.muted);
        submitBtn.textContent = data.next_label || (muted ? "Off" : "On");
        submitBtn.classList.toggle("toggle-on", !muted);
        submitBtn.classList.toggle("toggle-off", muted);
        const row = form.closest(".company-row");
        if (row) {
          if (data.channel === "calendar") row.dataset.mutedCal = String(muted);
          if (data.channel === "news") row.dataset.mutedNews = String(muted);
          applyCompanyFilter();
        }
      } else if (mode === "remove") {
        const row = form.closest(".company-row");
        if (row && row.dataset.holding === "true") {
          row.dataset.watchlist = "false";
          row.querySelector('[data-badge="watchlist"]')?.remove();
          form.remove();
          applyCompanyFilter();
        } else if (row) {
          const idx = companyRows.indexOf(row);
          if (idx >= 0) companyRows.splice(idx, 1);
          row.remove();
          applyCompanyFilter();
        }
      } else if (mode === "mark-seen") {
        for (const badge of document.querySelectorAll('[data-badge="changed"]')) {
          badge.remove();
        }
        form.remove();
      }
    } catch (_) {
      setStatus("Could not reach the server. Refresh and try again.", "error");
    } finally {
      if (submitBtn && submitBtn.isConnected) submitBtn.disabled = false;
    }
  }

  document.addEventListener("submit", (event) => {
    const form = event.target.closest("form");
    if (!form) return;
    const submitBtn = form.querySelector('button[type="submit"]');
    const mode = form.dataset.async || submitBtn?.dataset.asyncBtn;
    if (!mode) return;
    event.preventDefault();
    if (submitBtn) submitBtn.disabled = true;
    submitQueue = submitQueue.then(() => runAsyncSubmit(form, submitBtn, mode));
  });

  // Format exact-time event rows and timezone label in the browser's local timezone.
  try {
    const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (browserTz) {
      const tzNameFmt = new Intl.DateTimeFormat("en-GB", {
        timeZone: browserTz,
        timeZoneName: "short",
      });
      const displayTz =
        tzNameFmt.formatToParts(new Date()).find((p) => p.type === "timeZoneName")?.value ||
        browserTz;
      for (const el of document.querySelectorAll("[data-local-tz]")) {
        el.textContent = displayTz;
      }
      const fmt = new Intl.DateTimeFormat("en-GB", {
        weekday: "short",
        day: "2-digit",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
        timeZone: browserTz,
        timeZoneName: "short",
      });
      for (const el of document.querySelectorAll("time[data-local-time][datetime]")) {
        const dt = new Date(el.getAttribute("datetime") || "");
        if (Number.isNaN(dt.getTime())) continue;
        const parts = Object.fromEntries(fmt.formatToParts(dt).map((p) => [p.type, p.value]));
        const tzPart = parts.timeZoneName || displayTz;
        if (parts.weekday && parts.day && parts.month && parts.hour && parts.minute) {
          el.textContent = `${parts.weekday} ${parts.day} ${parts.month}, ${parts.hour}:${parts.minute} ${tzPart}`;
        }
      }
    }
  } catch (_) {
    // Keep server-rendered fallback times if Intl is unavailable.
  }

  // 4. Calendar view: orthogonal client-side Scope/Type filtering + clickable Month grid.
  const calControls = document.querySelector("[data-cal-controls]");
  const agendaView = document.getElementById("calendar-agenda-view");
  const monthView = document.getElementById("calendar-month-view");
  if (calControls && agendaView && monthView) {
    let activeScope = calControls.dataset.activeScope || "all";
    let activeType = calControls.dataset.activeType || "all";
    let activeDisplay = calControls.dataset.activeDisplay || "agenda";
    const todayIso = agendaView.dataset.today || new Date().toISOString().slice(0, 10);
    const [initYear, initMonth] = todayIso.split("-").map((n) => Number.parseInt(n, 10));
    let monthYear = Number.isFinite(initYear) ? initYear : new Date().getFullYear();
    let monthIndex = Number.isFinite(initMonth) ? initMonth - 1 : new Date().getMonth();
    let selectedDay = "";

    const scopeLinks = Array.from(calControls.querySelectorAll("[data-filter-scope]"));
    const typeLinks = Array.from(calControls.querySelectorAll("[data-filter-type]"));
    const displayBtns = Array.from(calControls.querySelectorAll("[data-display-mode]"));
    const agendaGroups = Array.from(agendaView.querySelectorAll("[data-cal-group]"));
    const emptyBox = document.getElementById("calendar-filter-empty");
    const recentList = document.getElementById("recent-event-list");
    const recentCount = document.getElementById("recent-count");

    function matchesCalendarRow(row) {
      if (activeScope === "holdings" && row.dataset.holding !== "true") return false;
      if (activeScope === "watchlist" && row.dataset.watchlist !== "true") return false;
      if (activeType === "earnings" && row.dataset.eventCategory !== "earnings") return false;
      if (activeType === "other" && row.dataset.eventCategory === "earnings") return false;
      return true;
    }

    function syncUrl() {
      const params = new URLSearchParams();
      params.set("view", "upcoming");
      if (activeScope !== "all") params.set("scope", activeScope);
      if (activeType !== "all") params.set("type", activeType);
      if (activeDisplay !== "agenda") params.set("display", activeDisplay);
      window.history.replaceState(null, "", `/?${params.toString()}`);
    }

    function getMatchingUpcomingRows() {
      return Array.from(agendaView.querySelectorAll(".event-row")).filter((row) => !row.hidden);
    }

    function renderMonthGrid() {
      const rows = getMatchingUpcomingRows();
      const byDate = new Map();
      for (const row of rows) {
        const d = row.dataset.eventDate || "";
        if (!d) continue;
        if (!byDate.has(d)) byDate.set(d, []);
        byDate.get(d).push(row);
      }

      monthView.textContent = "";
      const monthStart = new Date(Date.UTC(monthYear, monthIndex, 1));
      const monthLabel = new Intl.DateTimeFormat("en-GB", {
        month: "long",
        year: "numeric",
        timeZone: "UTC",
      }).format(monthStart);

      const head = document.createElement("div");
      head.className = "month-head";
      const prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "button secondary btn-sm";
      prevBtn.textContent = "← Prev";
      prevBtn.addEventListener("click", () => {
        monthIndex -= 1;
        if (monthIndex < 0) {
          monthIndex = 11;
          monthYear -= 1;
        }
        selectedDay = "";
        renderMonthGrid();
      });

      const title = document.createElement("h2");
      title.className = "month-title";
      title.textContent = monthLabel;

      const nextBtn = document.createElement("button");
      nextBtn.type = "button";
      nextBtn.className = "button secondary btn-sm";
      nextBtn.textContent = "Next →";
      nextBtn.addEventListener("click", () => {
        monthIndex += 1;
        if (monthIndex > 11) {
          monthIndex = 0;
          monthYear += 1;
        }
        selectedDay = "";
        renderMonthGrid();
      });

      head.append(prevBtn, title, nextBtn);
      monthView.append(head);

      const grid = document.createElement("div");
      grid.className = "month-grid";
      for (const wd of ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]) {
        const cell = document.createElement("div");
        cell.className = "month-weekday";
        cell.textContent = wd;
        grid.append(cell);
      }

      const firstWeekday = (monthStart.getUTCDay() + 6) % 7; // Mon=0..Sun=6
      const daysInMonth = new Date(Date.UTC(monthYear, monthIndex + 1, 0)).getUTCDate();

      for (let i = 0; i < firstWeekday; i += 1) {
        const blank = document.createElement("div");
        blank.className = "month-day empty-day";
        grid.append(blank);
      }

      const ymPrefix = `${monthYear}-${String(monthIndex + 1).padStart(2, "0")}`;
      for (let day = 1; day <= daysInMonth; day += 1) {
        const iso = `${ymPrefix}-${String(day).padStart(2, "0")}`;
        const dayRows = byDate.get(iso) || [];
        const isToday = iso === todayIso;
        const isSelected = iso === selectedDay;
        const cell = document.createElement(dayRows.length ? "button" : "div");
        cell.className = "month-day";
        if (isToday) cell.classList.add("is-today");
        if (dayRows.length) {
          cell.type = "button";
          cell.classList.add("has-events");
          cell.setAttribute("aria-pressed", String(isSelected));
          if (isSelected) cell.classList.add("selected");
          cell.addEventListener("click", () => {
            selectedDay = selectedDay === iso ? "" : iso;
            renderMonthGrid();
          });
        }

        const top = document.createElement("div");
        top.className = "month-day-top";
        const num = document.createElement("span");
        num.className = "month-day-num";
        num.textContent = String(day);
        top.append(num);
        if (dayRows.length) {
          const count = document.createElement("span");
          count.className = "month-day-count";
          count.textContent = String(dayRows.length);
          top.append(count);
        }
        cell.append(top);

        if (dayRows.length) {
          const dots = document.createElement("div");
          dots.className = "month-dots";
          for (const evRow of dayRows.slice(0, 6)) {
            const dot = document.createElement("span");
            dot.className =
              evRow.dataset.eventCategory === "earnings"
                ? "month-dot earnings"
                : "month-dot other";
            dot.title = `${evRow.dataset.eventCompany || ""} · ${evRow.dataset.eventSummary || ""}`;
            dots.append(dot);
          }
          cell.append(dots);
        }
        grid.append(cell);
      }
      monthView.append(grid);

      const dayPanel = document.createElement("div");
      dayPanel.className = "month-day-panel";
      if (selectedDay && byDate.has(selectedDay)) {
        const panelHead = document.createElement("div");
        panelHead.className = "month-day-panel-head";
        const heading = document.createElement("h3");
        heading.textContent = `${selectedDay} (${byDate.get(selectedDay).length})`;
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.className = "button quiet btn-sm";
        clearBtn.textContent = "Clear";
        clearBtn.addEventListener("click", () => {
          selectedDay = "";
          renderMonthGrid();
        });
        panelHead.append(heading, clearBtn);
        const list = document.createElement("ul");
        list.className = "event-list";
        for (const origRow of byDate.get(selectedDay)) {
          list.append(origRow.cloneNode(true));
        }
        dayPanel.append(panelHead, list);
      } else {
        const hint = document.createElement("p");
        hint.className = "muted small";
        hint.textContent = rows.length
          ? "Select a highlighted day to view its events."
          : "No upcoming events match the current filters.";
        dayPanel.append(hint);
      }
      monthView.append(dayPanel);
    }

    function applyCalendarState(updateHistory) {
      for (const link of scopeLinks) {
        if (link.dataset.filterScope === activeScope) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      }
      for (const link of typeLinks) {
        if (link.dataset.filterType === activeType) {
          link.setAttribute("aria-current", "true");
        } else {
          link.removeAttribute("aria-current");
        }
      }
      for (const btn of displayBtns) {
        btn.setAttribute("aria-pressed", String(btn.dataset.displayMode === activeDisplay));
      }

      let totalVisible = 0;
      for (const group of agendaGroups) {
        const rows = Array.from(group.querySelectorAll(".event-row"));
        let groupVisible = 0;
        for (const row of rows) {
          const show = matchesCalendarRow(row);
          row.hidden = !show;
          if (show) groupVisible += 1;
        }
        group.hidden = groupVisible === 0;
        const countEl = group.querySelector(".group-count");
        if (countEl) countEl.textContent = `(${groupVisible})`;
        totalVisible += groupVisible;
      }
      if (emptyBox) emptyBox.hidden = totalVisible > 0;

      if (recentList) {
        let visRecent = 0;
        for (const row of recentList.querySelectorAll(".event-row")) {
          const show = matchesCalendarRow(row);
          row.hidden = !show;
          if (show) visRecent += 1;
        }
        if (recentCount) recentCount.textContent = String(visRecent);
      }

      agendaView.hidden = activeDisplay === "month";
      monthView.hidden = activeDisplay !== "month";
      if (activeDisplay === "month") {
        renderMonthGrid();
      }
      if (updateHistory) syncUrl();
    }

    for (const link of scopeLinks) {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        activeScope = link.dataset.filterScope || "all";
        applyCalendarState(true);
      });
    }
    for (const link of typeLinks) {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        activeType = link.dataset.filterType || "all";
        applyCalendarState(true);
      });
    }
    for (const btn of displayBtns) {
      btn.addEventListener("click", () => {
        activeDisplay = btn.dataset.displayMode || "agenda";
        applyCalendarState(true);
      });
    }

    if (activeDisplay === "month") {
      renderMonthGrid();
    }
  }
})();
