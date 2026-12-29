// ─── Tab Navigation ────────────────────────────────────────────────────────

function switchIntegTab(name) {
  document.querySelectorAll("#integTabs .settings-tab").forEach(function (btn) {
    btn.classList.toggle("active", btn.dataset.tab === name);
  });
  document.querySelectorAll(".settings-tab-panel").forEach(function (panel) {
    panel.classList.toggle("active", panel.id === "tab-" + name);
  });
  var subContainer = document.getElementById("integrationsSidebarSub");
  if (subContainer) subContainer.classList.add("open");
  var toggleBtn = document.getElementById("integrationsSidebarToggle");
  if (toggleBtn) toggleBtn.classList.remove("collapsed");
  document.querySelectorAll(".sidebar-sub-link[data-integ-tab]").forEach(function (a) {
    a.classList.toggle("active", a.dataset.integTab === name);
  });
  try {
    history.replaceState(null, "", "#" + name);
    localStorage.setItem("integActiveTab", name);
  } catch (e) {}
}

(function restoreIntegTab() {
  var hash = "";
  try { hash = (window.location.hash || "").replace("#", "").trim(); } catch (e) {}
  // Read from the DOM instead of a hardcoded list, so tabs an extension
  // registers dynamically (see registry.py's resolve_dynamic_tabs(), which
  // adds extra buttons to #integTabs at render time) are restorable via
  // #hash exactly like the built-in ones.
  var valid = Array.prototype.map.call(
    document.querySelectorAll("#integTabs .settings-tab"),
    function (btn) { return btn.dataset.tab; }
  );
  // Honor a valid #hash deep-link (e.g. from a sidebar sub-link), otherwise
  // always start on the overview — matching settings.js's restoreTab(). We
  // deliberately do NOT restore the last tab from localStorage here, so that
  // opening the main "Integrations" entry shows the overview rather than the
  // previously viewed sub-tab.
  var tab = (hash && valid.indexOf(hash) !== -1) ? hash : "overview";
  if (valid.indexOf(tab) === -1) tab = "overview";
  switchIntegTab(tab);
})();

// ─── Deep link from the Modulmanager ("Open module" button) ───────────────
// The ?open=<item_id> half moved to static/extension_cards.js, which is loaded
// by EVERY page that renders extension cards -- Integrations, Notifications
// and (since module cards left the Third Party tab) Module Settings. Keeping
// it here meant "Open module" only worked on the one page that happens to load
// this file. restoreIntegTab() above still handles the #tab half, which is
// genuinely this page's business.

// ─── Third Party tab: collapsible integration cards ───────────────────────
// toggleIntegCollapse/restoreIntegCollapse and the thirdparty-toggle load/
// save helpers used to live here; they moved to static/extension_cards.js
// (included from integrations.html and notifications.html) so extension
// cards behave identically wherever they're rendered, not just here. See
// that file for the implementation.

// ===== Settings Caching Helper =====
let _combinedSettingsPromise = null;
function _getSettings() {
  if (!_combinedSettingsPromise) {
    _combinedSettingsPromise = (async () => {
      try {
        const resp = await fetch("/api/settings");
        return await resp.json();
      } catch (e) {
        console.error("Failed to load settings:", e);
        return {};
      }
    })();
  }
  return _combinedSettingsPromise;
}

// ===== Seerr =====
async function loadIntegrations() {
  try {
    const data = await _getSettings();
    const el1 = document.getElementById("seerrUrl");
    const el2 = document.getElementById("seerrApiKey");
    if (el1) el1.value = data.seerr_url || "";
    if (el2) el2.value = data.seerr_api_key || "";
  } catch (e) {
    showToast(t("Einstellungen konnten nicht geladen werden: ", "Settings could not be loaded: ") + e.message);
  }
}

function _seerrIsConfigured() {
  const url = (document.getElementById("seerrUrl")?.value || "").trim();
  const key = (document.getElementById("seerrApiKey")?.value || "").trim();
  return !!(url && key);
}

async function saveSeerrSettings() {
  const url = (document.getElementById("seerrUrl")?.value || "").trim();
  const key = (document.getElementById("seerrApiKey")?.value || "").trim();
  try {
    const resp = await fetch("/api/settings/seerr", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ seerr_url: url, seerr_api_key: key }),
    });
    const data = await resp.json();
    if (data.ok) {
      showToast(t("Seerr-Einstellungen gespeichert", "Seerr settings saved"));
      // Configuration may have changed — re-evaluate the calendar Seerr sub-option
      window._seerrConfigured = _seerrIsConfigured();
      if (typeof _applyCalendarSeerrState === "function") _applyCalendarSeerrState();
      if (typeof loadSeerrAuto === "function") loadSeerrAuto();
    } else {
      showToast(data.error || t("Fehler beim Speichern", "Could not save"));
    }
  } catch (e) {
    showToast(t("Fehler: " + e.message, "Error: " + e.message));
  }
}

// ===== Seerr auto-download =====
var _seerrAutoData = null;

// Map API error codes to readable DE/EN texts.
function _seerrAutoError(code) {
  switch (code) {
    case "invalid_interval":
      return t("Ungültiges Intervall (5 bis 1440 Minuten).", "Invalid interval (5 to 1440 minutes).");
    case "invalid_paths":
      return t("Ungültiger Downloadpfad.", "Invalid download path.");
    case "invalid_payload":
      return t("Ungültige Eingabe.", "Invalid input.");
    case "forbidden":
      return t("Nur für Administratoren.", "Administrators only.");
    case "disabled":
      return t("Der automatische Download ist ausgeschaltet.", "Automatic download is turned off.");
    case "not_configured":
      return t("Seerr ist nicht verbunden.", "Seerr is not connected.");
    default:
      return code || t("Unbekannter Fehler", "Unknown error");
  }
}

function _seerrAutoFmtTime(iso) {
  if (!iso) return "–";
  // The backend sends UTC; treat a missing zone designator as UTC.
  const s = /([zZ]|[+-]\d\d:?\d\d)$/.test(iso) ? iso : iso + "Z";
  const d = new Date(s);
  if (isNaN(d.getTime())) return "–";
  return d.toLocaleString(window.__LANG === "de" ? "de-DE" : "en-US", {
    dateStyle: "medium", timeStyle: "short",
  });
}

function _seerrAutoBuildSelect(sourceId, kind, data) {
  const sel = document.createElement("select");
  sel.className = "integ-select";
  sel.dataset.source = sourceId;
  sel.dataset.kind = kind;
  const def = document.createElement("option");
  def.value = "";
  def.textContent = t("Standard-Downloadpfad", "Default download path");
  sel.appendChild(def);
  (data.custom_paths || []).forEach(function (cp) {
    const o = document.createElement("option");
    o.value = String(cp.id);
    o.textContent = cp.name;
    o.title = cp.path || "";
    sel.appendChild(o);
  });
  // Saved on change, like every other setting on this page.
  sel.addEventListener("change", saveSeerrAuto);
  const cur = ((data.paths || {})[sourceId] || {})[kind];
  sel.value = cur === null || cur === undefined ? "" : String(cur);
  // A stored id that no longer exists falls back to the default entry.
  if (sel.value !== (cur === null || cur === undefined ? "" : String(cur))) sel.value = "";
  return sel;
}

function _seerrAutoRender(data) {
  _seerrAutoData = data;
  const en = document.getElementById("seerrAutoEnabled");
  const iv = document.getElementById("seerrAutoInterval");
  const sp = document.getElementById("seerrAutoSpecials");
  if (en) en.checked = !!data.enabled;
  if (iv) iv.value = data.interval_minutes;
  if (sp) sp.checked = !!data.include_specials;

  const warn = document.getElementById("seerrAutoNotConfigured");
  if (warn) warn.hidden = !!data.configured;
  const run = document.getElementById("seerrAutoRunBtn");
  if (run) run.disabled = !(data.enabled && data.configured);

  const body = document.getElementById("seerrAutoPathsBody");
  if (body) {
    body.textContent = "";
    (data.sources || []).forEach(function (src) {
      const tr = document.createElement("tr");
      const th = document.createElement("td");
      th.dataset.label = t("Quelle", "Source");
      th.className = "integ-auto-source";
      th.textContent = src.label;
      tr.appendChild(th);
      [["series", t("Serien", "Series")], ["movies", t("Filme", "Movies")]].forEach(function (k) {
        const td = document.createElement("td");
        td.dataset.label = k[1];
        if (src[k[0]]) td.appendChild(_seerrAutoBuildSelect(src.id, k[0], data));
        else td.textContent = "—";
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
  }
  _seerrAutoRenderExcluded(data);
  _seerrAutoRenderStatus(data);
}

// Why a source is not used (codes from seerr_auto._EXCLUDED_REASONS).
function _seerrAutoReason(code) {
  switch (code) {
    case "no_id_since_redesign":
      return t("liefert seit dem Seitenumbau keine IMDb-ID mehr, Treffer sind nicht prüfbar",
               "no longer provides an IMDb ID since its redesign, hits cannot be verified");
    case "title_lookup_only":
      return t("die ID stammt nur aus einer Titelsuche, nicht von der Seite selbst",
               "its ID only comes from a title lookup, not from the site itself");
    case "adult":
      return t("Adult-Quelle, wird nie automatisch genutzt", "adult source, never used automatically");
    case "module":
      return t("Quelle aus einem Modul, ob sie eine ID liefert, ist nicht bekannt",
               "module source, whether it provides an ID is unknown");
    default:
      return t("liefert keine IMDb-ID, Treffer sind nicht prüfbar",
               "provides no IMDb ID, hits cannot be verified");
  }
}

function _seerrAutoRenderExcluded(data) {
  const list = document.getElementById("seerrAutoExcluded");
  if (!list) return;
  list.textContent = "";
  (data.excluded_sources || []).forEach(function (src) {
    const li = document.createElement("li");
    const name = document.createElement("strong");
    name.textContent = src.label;
    li.appendChild(name);
    li.appendChild(document.createTextNode(" – " + _seerrAutoReason(src.reason)));
    list.appendChild(li);
  });
}

async function refreshSeerrAutoStatus() {
  try {
    const resp = await fetch("/api/seerr/auto");
    if (!resp.ok) return;
    _seerrAutoRenderStatus(await resp.json());
  } catch (e) {
    /* the next manual reload shows it */
  }
}

function _seerrAutoRenderStatus(data) {
  const box = document.getElementById("seerrAutoStatus");
  if (!box) return;
  const st = data.status || {};
  const c = st.counts || {};
  const parts = [];
  parts.push(data.enabled ? t("An", "On") : t("Aus", "Off"));
  if (st.busy) parts.push(t("läuft gerade", "running now"));
  parts.push(t("Letzter Lauf: ", "Last run: ") + _seerrAutoFmtTime(st.last_run));
  parts.push(t("Nächster Lauf: ", "Next run: ") + _seerrAutoFmtTime(st.next_run));
  const counts = [
    t("Übernommen: ", "Accepted: ") + ((c.queued || 0) + (c.autosync || 0)),
    t("Kein Treffer: ", "No match: ") + (c.no_match || 0),
    t("Mehrdeutig: ", "Ambiguous: ") + (c.ambiguous || 0),
    t("Keine ID: ", "No ID: ") + (c.no_id || 0),
    t("Fehler: ", "Errors: ") + (c.error || 0),
  ];
  box.textContent = "";
  [parts.join(" · "), counts.join(" · ")].forEach(function (line) {
    const d = document.createElement("div");
    d.textContent = line;
    box.appendChild(d);
  });
  if (st.last_error) {
    const e = document.createElement("div");
    e.className = "integ-auto-error";
    e.textContent = t("Letzter Fehler: ", "Last error: ") + st.last_error;
    box.appendChild(e);
  }
}

async function loadSeerrAuto() {
  const section = document.getElementById("seerrAutoSection");
  if (!section) return;
  try {
    const resp = await fetch("/api/seerr/auto");
    if (resp.status === 403) { section.hidden = true; return; }
    const data = await resp.json();
    if (!resp.ok) {
      showToast(_seerrAutoError(data.error));
      return;
    }
    _seerrAutoRender(data);
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}

function _seerrAutoCollect() {
  const paths = {};
  document.querySelectorAll("#seerrAutoPathsBody select").forEach(function (sel) {
    const src = sel.dataset.source;
    if (!paths[src]) paths[src] = {};
    paths[src][sel.dataset.kind] = sel.value === "" ? null : parseInt(sel.value, 10);
  });
  return {
    enabled: !!document.getElementById("seerrAutoEnabled")?.checked,
    interval_minutes: parseInt(document.getElementById("seerrAutoInterval")?.value, 10),
    include_specials: !!document.getElementById("seerrAutoSpecials")?.checked,
    paths: paths,
  };
}

async function saveSeerrAuto() {
  const payload = _seerrAutoCollect();
  if (!(payload.interval_minutes >= 5 && payload.interval_minutes <= 1440)) {
    showToast(_seerrAutoError("invalid_interval"));
    if (_seerrAutoData) _seerrAutoRender(_seerrAutoData);   // back to what is stored
    return;
  }
  try {
    const resp = await fetch("/api/seerr/auto", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      showToast(_seerrAutoError(data.error));
      if (_seerrAutoData) _seerrAutoRender(_seerrAutoData);
      return;
    }
    // Only the status follows: rebuilding the table would take the select the
    // user is in away from under the pointer.
    _seerrAutoData = data;
    const run = document.getElementById("seerrAutoRunBtn");
    if (run) run.disabled = !(data.enabled && data.configured);
    _seerrAutoRenderStatus(data);
    showToast(t("Automatische Downloads gespeichert", "Automatic downloads saved"));
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}

async function runSeerrAuto() {
  const btn = document.getElementById("seerrAutoRunBtn");
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch("/api/seerr/auto/run", { method: "POST" });
    const data = await resp.json().catch(function () { return {}; });
    if (!resp.ok) {
      showToast(_seerrAutoError(data.error));
      return;
    }
    showToast(t("Prüfung gestartet", "Check started"));
    // Give the run a moment, then refresh the status line only: reloading the
    // whole section would throw away edits that are not saved yet.
    setTimeout(refreshSeerrAutoStatus, 3000);
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ===== CineInfo =====
async function loadCineinfoSettings() {
  try {
    const data = await _getSettings();
    const d = data.cineinfo || {};

    const keyEl = document.getElementById("cineinfoApiKey");
    const countryEl = document.getElementById("cineinfoCountry");
    const provEl = document.getElementById("cineinfoShowProviders");
    const fskEl = document.getElementById("cineinfoShowFsk");
    const genresEl = document.getElementById("cineinfoShowGenres");
    const ratingEl = document.getElementById("cineinfoShowRating");
    const recEl = document.getElementById("cineinfoShowRecommendations");
    const trailerEl = document.getElementById("cineinfoShowTrailer");
    const hRatingEl = document.getElementById("cineinfoShowHoverRating");
    const hGenresEl = document.getElementById("cineinfoShowHoverGenres");
    const hFskEl = document.getElementById("cineinfoShowHoverFsk");
    const advancedSearchEl = document.getElementById("cineinfoAdvancedSearch");
    const calendarEl = document.getElementById("cineinfoCalendar");

    if (keyEl) keyEl.value = d.tmdb_api_key || "";
    if (countryEl) countryEl.value = d.country || "DE";
    if (provEl) provEl.checked = d.show_providers !== "0";
    if (fskEl) fskEl.checked = d.show_fsk !== "0";
    if (genresEl) genresEl.checked = d.show_genres === "1";
    if (ratingEl) ratingEl.checked = d.show_rating === "1";
    if (recEl) recEl.checked = d.show_recommendations !== "0";
    if (trailerEl) trailerEl.checked = d.show_trailer !== "0";
    const backdropEl = document.getElementById("cineinfoShowBackdrop");
    if (backdropEl) backdropEl.checked = d.show_backdrop !== "0";
    if (hRatingEl) hRatingEl.checked = d.show_hover_rating === "1";
    if (hGenresEl) hGenresEl.checked = d.show_hover_genres === "1";
    if (hFskEl) hFskEl.checked = d.show_hover_fsk === "1";
    _loadPillOrder(d.provider_order || "", d.cineinfo_sources || []);
    if (advancedSearchEl) {
      advancedSearchEl.checked = d.advanced_search === "1";
      const sidebarAdvancedSearch = document.getElementById("sidebarAdvancedSearch");
      if (sidebarAdvancedSearch) {
        sidebarAdvancedSearch.style.display = d.advanced_search === "1" ? "flex" : "none";
      }
    }
    if (calendarEl) {
      calendarEl.checked = d.calendar === "1";
      const sidebarCalendar = document.getElementById("sidebarCalendar");
      if (sidebarCalendar) {
        sidebarCalendar.style.display = d.calendar === "1" ? "flex" : "none";
      }
    }
    const calSeerrEl = document.getElementById("cineinfoCalendarSeerr");
    if (calSeerrEl) calSeerrEl.checked = d.calendar_seerr === "1";
    const calMediathekEl = document.getElementById("cineinfoCalendarMediathek");
    if (calMediathekEl) calMediathekEl.checked = d.calendar_mediathek === "1";
    const calLibraryEl = document.getElementById("cineinfoCalendarLibrary");
    if (calLibraryEl) calLibraryEl.checked = d.calendar_library === "1";
    const calIntervalEl = document.getElementById("cineinfoCalendarRefreshInterval");
    if (calIntervalEl) calIntervalEl.value = d.calendar_refresh_interval || "24";

    // Remember whether Seerr is configured (server-evaluated) for the gating check
    window._seerrConfigured = !!data.seerr_configured;
    _applyCalendarSeerrState();
  } catch (e) {
    showToast(t("CineInfo-Einstellungen konnten nicht geladen werden: ", "CineInfo-Settings could not be loaded: ") + e.message);
  }
}

// The "Show Seerr requests in calendar" sub-option is only changeable when the
// calendar is enabled AND a Seerr integration is configured.
function _applyCalendarSeerrState() {
  const calEl = document.getElementById("cineinfoCalendar");
  const subEl = document.getElementById("cineinfoCalendarSeerr");
  const hint = document.getElementById("cineinfoCalendarSeerrHint");
  const mediathekEl = document.getElementById("cineinfoCalendarMediathek");
  const libraryEl = document.getElementById("cineinfoCalendarLibrary");
  const intervalEl = document.getElementById("cineinfoCalendarRefreshInterval");

  const calendarOn = !!(calEl && calEl.checked);
  if (mediathekEl) mediathekEl.disabled = !calendarOn;
  if (libraryEl) libraryEl.disabled = !calendarOn;
  if (intervalEl) intervalEl.disabled = !calendarOn;

  if (!subEl) return;
  const seerrOk = (typeof _seerrIsConfigured === "function" && _seerrIsConfigured()) || !!window._seerrConfigured;
  const enabled = calendarOn && seerrOk;
  subEl.disabled = !enabled;
  if (hint) hint.style.display = enabled ? "none" : "block";
}

async function saveCineinfoSettings() {
  const key = (document.getElementById("cineinfoApiKey")?.value || "").trim();
  const country = (document.getElementById("cineinfoCountry")?.value || "DE");
  try {
    const resp = await fetch("/api/settings/cineinfo", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tmdb_api_key: key, country }),
    });
    const data = await resp.json();
    showToast(data.ok ? t("CineInfo gespeichert","CineInfo saved") : (data.error || t("Fehler", "Error")));
  } catch (e) {
    showToast(t("Fehler: " + e.message, "Error: " + e.message));
  }
}

async function saveCineinfoDisplayOptions() {
  const show_providers = document.getElementById("cineinfoShowProviders")?.checked ? "1" : "0";
  const show_fsk = document.getElementById("cineinfoShowFsk")?.checked ? "1" : "0";
  const show_genres = document.getElementById("cineinfoShowGenres")?.checked ? "1" : "0";
  const show_rating = document.getElementById("cineinfoShowRating")?.checked ? "1" : "0";
  const show_recommendations = document.getElementById("cineinfoShowRecommendations")?.checked ? "1" : "0";
  const show_trailer = document.getElementById("cineinfoShowTrailer")?.checked ? "1" : "0";
  const show_backdrop = document.getElementById("cineinfoShowBackdrop")?.checked ? "1" : "0";
  const show_hover_rating = document.getElementById("cineinfoShowHoverRating")?.checked ? "1" : "0";
  const show_hover_genres = document.getElementById("cineinfoShowHoverGenres")?.checked ? "1" : "0";
  const show_hover_fsk = document.getElementById("cineinfoShowHoverFsk")?.checked ? "1" : "0";
  const advanced_search = document.getElementById("cineinfoAdvancedSearch")?.checked ? "1" : "0";
  const calendar = document.getElementById("cineinfoCalendar")?.checked ? "1" : "0";
  // Sub-option: only meaningful when the calendar is on and Seerr is configured
  const calSeerrEl = document.getElementById("cineinfoCalendarSeerr");
  const calendar_seerr = (calendar === "1" && calSeerrEl && calSeerrEl.checked && !calSeerrEl.disabled) ? "1" : "0";
  
  const calMediathekEl = document.getElementById("cineinfoCalendarMediathek");
  const calendar_mediathek = (calendar === "1" && calMediathekEl && calMediathekEl.checked) ? "1" : "0";
  const calLibraryEl = document.getElementById("cineinfoCalendarLibrary");
  const calendar_library = (calendar === "1" && calLibraryEl && calLibraryEl.checked) ? "1" : "0";
  const calIntervalEl = document.getElementById("cineinfoCalendarRefreshInterval");
  const calendar_refresh_interval = (calIntervalEl && calIntervalEl.value) || "24";

  // Instantly toggle sidebar menu link visibility
  const sidebarAdvancedSearch = document.getElementById("sidebarAdvancedSearch");
  if (sidebarAdvancedSearch) {
    sidebarAdvancedSearch.style.display = advanced_search === "1" ? "flex" : "none";
  }
  const sidebarCalendar = document.getElementById("sidebarCalendar");
  if (sidebarCalendar) {
    sidebarCalendar.style.display = calendar === "1" ? "flex" : "none";
  }
  // Re-evaluate the sub-option's enabled state (e.g. calendar was just toggled)
  _applyCalendarSeerrState();

  try {
    await fetch("/api/settings/cineinfo", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        show_providers, show_fsk, show_genres, show_rating, show_recommendations, show_trailer,
        show_backdrop,
        show_hover_rating, show_hover_genres, show_hover_fsk, advanced_search, calendar,
        calendar_seerr, calendar_mediathek, calendar_library, calendar_refresh_interval
      }),
    });
  } catch (e) { /* silent */ }
}

// ===== CineInfo Cache =====
async function clearCineinfoCache(btn) {
  if (btn) {
    btn.disabled = true;
    btn.textContent = t("Wird geleert…", "Clearing…");
  }
  try {
    const resp = await fetch("/api/tmdb/cache/clear", { method: "POST" });
    const data = await resp.json();
    if (data.ok) {
      showToast(t("Cache geleert — TMDB-Daten werden im Hintergrund neu geladen", "Cache cleared — TMDB data will be reloaded in the background"));
    } else {
      showToast(t("Fehler beim Leeren des Caches", "Error clearing cache"), "error");
    }
  } catch (e) {
    showToast(t("Fehler: " + e.message, "Error: " + e.message), "error");
  } finally {
    if (btn) {
      // Re-enable after a short delay so the user sees feedback
      setTimeout(() => {
        btn.disabled = false;
        btn.textContent = t("Cache leeren", "Clear cache");
      }, 2000);
    }
  }
}

// ===== Crunchyroll =====
async function loadCrunchyrollSettings() {
  try {
    const data = await _getSettings();
    const d = data.crunchyroll || {};
    window.__tmdbKeySet = !!(data.cineinfo && data.cineinfo.tmdb_api_key);
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
    const chk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = v; };

    chk("crEnabled", d.enabled === "1");
    set("crEmail", d.email || "");
    set("crLocale", d.locale || "de-DE");
    chk("crAnon", d.anon === "1");
    chk("crShowProviders", d.show_providers !== "0");
    chk("crCalSimulcast", d.calendar_simulcast === "1");
    chk("crCalWatchlist", d.calendar_watchlist === "1");
    chk("crCalLists", d.calendar_lists === "1");
    window.__crProfileId = d.profile_id || "";

    // Password is never returned; only show whether one is stored.
    const pw = document.getElementById("crPassword");
    if (pw) {
      pw.value = "";
      pw.placeholder = d.has_password
        ? t("•••••••• (gespeichert)", "•••••••• (saved)")
        : t("Wird verschlüsselt gespeichert", "Stored encrypted");
    }
    _applyCrunchyrollState();
    // Populate the profile selector if we have an account login configured.
    if (d.enabled === "1" && d.anon !== "1" && (d.email || "")) {
      _loadCrProfiles(window.__crProfileId);
    }
  } catch (e) {
    showToast(t("Crunchyroll-Einstellungen konnten nicht geladen werden: ", "Crunchyroll settings could not be loaded: ") + e.message);
  }
}

// Fill the profile dropdown from the account; called on load and after a test.
async function _loadCrProfiles(selectedId) {
  try {
    const resp = await fetch("/api/settings/crunchyroll/profiles");
    const d = await resp.json();
    _populateCrProfiles(d.profiles || [], selectedId);
  } catch (e) { /* silent */ }
}

function _populateCrProfiles(profiles, selectedId) {
  const sel = document.getElementById("crProfile");
  const row = document.getElementById("crProfileRow");
  if (!sel || !row) return;
  if (!profiles.length) { row.style.display = "none"; return; }
  const want = selectedId || window.__crProfileId || "";
  sel.innerHTML = "";
  profiles.forEach(function (p) {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.name + (p.is_primary ? " " + t("(Haupt)", "(primary)") : "");
    if (p.id === want) opt.selected = true;
    sel.appendChild(opt);
  });
  window.__crProfileId = sel.value;
  const anon = !!document.getElementById("crAnon")?.checked;
  const enabled = !!document.getElementById("crEnabled")?.checked;
  row.style.display = (enabled && !anon) ? "flex" : "none";
}

// Enable/disable Crunchyroll inputs depending on the master + anonymous toggles.
function _applyCrunchyrollState() {
  const enabled = !!document.getElementById("crEnabled")?.checked;
  const anon = !!document.getElementById("crAnon")?.checked;
  ["crEmail", "crPassword", "crLocale", "crAnon", "crShowProviders",
   "crCalSimulcast", "crCalWatchlist", "crCalLists", "crTestBtn"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
  // Account-only inputs are pointless in anonymous mode.
  ["crEmail", "crPassword", "crProfile"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el && enabled) el.disabled = anon;
  });
  const profileRow = document.getElementById("crProfileRow");
  if (profileRow && (!enabled || anon)) profileRow.style.display = "none";

  // Calendar sync needs TMDB (CineInfo) for the episode dates.
  const tmdbOk = !!window.__tmdbKeySet;
  // Simulcast sync is tied to the master Crunchyroll display toggle.
  const simEl = document.getElementById("crCalSimulcast");
  if (simEl) simEl.disabled = !enabled || !tmdbOk;
  // Watchlist & custom-list sync are personal-account features: they need the
  // master switch on, a real (non-anonymous) account and TMDB.
  ["crCalWatchlist", "crCalLists"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled || !tmdbOk || anon;
  });
  const hint = document.getElementById("crCalTmdbHint");
  if (hint) hint.style.display = (enabled && !tmdbOk) ? "block" : "none";
}

async function saveCrunchyrollSettings() {
  const email = (document.getElementById("crEmail")?.value || "").trim();
  const locale = (document.getElementById("crLocale")?.value || "de-DE");
  const pwEl = document.getElementById("crPassword");
  const password = (pwEl?.value || "").trim();
  const body = { email, locale };
  if (password) body.password = password;     // only send when actually typed
  try {
    const resp = await fetch("/api/settings/crunchyroll", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (data.ok) {
      showToast(t("Crunchyroll gespeichert", "Crunchyroll saved"));
      if (pwEl && password) {
        pwEl.value = "";
        pwEl.placeholder = t("•••••••• (gespeichert)", "•••••••• (saved)");
      }
    } else {
      showToast(data.error || t("Fehler", "Error"));
    }
  } catch (e) {
    showToast(t("Fehler: " + e.message, "Error: " + e.message));
  }
}

// Persist the toggle-style options (and the locale) immediately on change.
async function saveCrunchyrollOptions() {
  _applyCrunchyrollState();
  const body = {
    enabled:            document.getElementById("crEnabled")?.checked ? "1" : "0",
    anon:               document.getElementById("crAnon")?.checked ? "1" : "0",
    show_providers:     document.getElementById("crShowProviders")?.checked ? "1" : "0",
    calendar_simulcast: document.getElementById("crCalSimulcast")?.checked ? "1" : "0",
    calendar_watchlist: document.getElementById("crCalWatchlist")?.checked ? "1" : "0",
    calendar_lists: document.getElementById("crCalLists")?.checked ? "1" : "0",
    locale:             document.getElementById("crLocale")?.value || "de-DE",
    profile_id:         document.getElementById("crProfile")?.value || "",
  };
  window.__crProfileId = body.profile_id;
  try {
    await fetch("/api/settings/crunchyroll", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch (e) { /* silent */ }
}

async function testCrunchyroll(btn) {
  const result = document.getElementById("crTestResult");
  if (btn) { btn.disabled = true; btn.textContent = t("Teste…", "Testing…"); }
  const body = {
    email:    (document.getElementById("crEmail")?.value || "").trim(),
    locale:   document.getElementById("crLocale")?.value || "de-DE",
    anon:     document.getElementById("crAnon")?.checked ? "1" : "0",
  };
  body.profile_id = document.getElementById("crProfile")?.value || window.__crProfileId || "";
  const pw = (document.getElementById("crPassword")?.value || "").trim();
  if (pw) body.password = pw;
  try {
    const resp = await fetch("/api/settings/crunchyroll/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await resp.json();
    if (result) {
      result.style.display = "block";
      if (d.ok) {
        let msg = d.mode === "anonymous"
          ? t("✓ Anonyme Verbindung erfolgreich", "✓ Anonymous connection successful")
          : t("✓ Angemeldet", "✓ Logged in");
        if (d.profile) msg += " · " + d.profile;
        if (d.mode === "account") msg += d.premium
          ? " · " + t("Premium aktiv", "Premium active")
          : " · " + t("kein Premium", "no Premium");
        result.textContent = msg;
        result.style.color = "var(--success, #2ecc71)";
        // Bottom toast, like other settings actions.
        showToast(msg, "success");
        // Populate the profile selector with the freshly returned profiles.
        if (Array.isArray(d.profiles) && d.profiles.length) {
          _populateCrProfiles(d.profiles, d.profile_id || window.__crProfileId);
        }
      } else {
        const map = {
          login_failed: t("✗ Login fehlgeschlagen — Zugangsdaten prüfen", "✗ Login failed — check credentials"),
          login_refused: t("✗ Nicht an den Zugangsdaten gescheitert: ", "✗ Not because of the credentials: ") + (d.detail || ""),
          missing_credentials: t("✗ Bitte E-Mail und Passwort angeben", "✗ Please enter email and password"),
          cloudflare: t("✗ Von Cloudflare blockiert — später erneut versuchen", "✗ Blocked by Cloudflare — try again later"),
          library_unavailable: t("✗ Crunchyroll-Bibliothek nicht verfügbar", "✗ Crunchyroll library unavailable"),
        };
        const errMsg = map[d.error] || t("✗ Verbindung fehlgeschlagen", "✗ Connection failed");
        result.textContent = errMsg;
        result.style.color = "var(--danger, #e74c3c)";
        showToast(errMsg, "error");
      }
    }
  } catch (e) {
    if (result) {
      result.style.display = "block";
      result.textContent = t("✗ Fehler: " + e.message, "✗ Error: " + e.message);
      result.style.color = "var(--danger, #e74c3c)";
    }
  } finally {
    if (btn) {
      setTimeout(() => { btn.disabled = false; btn.textContent = t("Verbindung testen", "Test connection"); _applyCrunchyrollState(); }, 300);
    }
  }
}

// ===== Toast =====
function showToast(msg, type) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.textContent = msg;
  t.className = "toast" + (type ? " toast-" + type : "");
  t.style.display = "";
  t.classList.remove("show");
  void t.offsetWidth;
  t.classList.add("show");
  clearTimeout(t._hideTimer);
  t._hideTimer = setTimeout(() => t.classList.remove("show"), 4000);
}

// ===== SyncPlay =====
async function loadSyncplaySettings() {
  try {
    const data = await _getSettings();
    const en = document.getElementById("spEnabled");
    if (en) en.checked = data.syncplay_enabled === "1";
    _applySyncplayState();
  } catch (e) {}
}

function _applySyncplayState() {
  const on = !!document.getElementById("spEnabled")?.checked;
  const row = document.getElementById("spOpenRow");
  if (row) row.style.display = on ? "" : "none";
}

async function saveSyncplaySettings() {
  const on = !!document.getElementById("spEnabled")?.checked;
  try {
    const resp = await fetch("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ syncplay_enabled: on }),
    });
    const data = await resp.json();
    if (data.error) { showToast(data.error); return; }
    _applySyncplayState();
    // Reload so the sidebar SyncPlay entry appears/disappears immediately.
    setTimeout(function () { location.reload(); }, 250);
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}


// ===== UpTime =====
// The built-in sites, which have hand-written checkbox rows in
// integrations.html. Anything beyond these comes from the monitor itself
// (GET /api/uptime/status -> sources, which includes sites registered by a
// module via uptime_monitor.register_monitor_site) and gets a row generated
// below -- so a module's source can be monitored without editing the template.
const _UPTIME_BUILTIN_SOURCES = ["aniworld", "sto", "filmpalast", "megakino",
  "filmo", "nineanime", "aniwaves", "hanime"];
// Every id the last /api/uptime/status answer knew about; what
// saveUptimeSettings() iterates when collecting the checkbox states.
let _UPTIME_SOURCES = _UPTIME_BUILTIN_SOURCES.slice();

/** Generate a tracking row for each monitored site that has no static one.
 *  DOM calls, not innerHTML: label and URL come from a module. */
function _renderThirdpartyUptimeTracks(sources) {
  const host = document.getElementById("uptimeThirdpartyTracks");
  if (!host) return;
  host.innerHTML = "";
  (sources || []).forEach(function (s) {
    if (!s || !s.id || _UPTIME_BUILTIN_SOURCES.indexOf(s.id) !== -1) return;
    const row = document.createElement("label");
    row.className = "settings-checkbox-row";
    row.setAttribute("for", "uptimeTrack_" + s.id);
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "chb-main";
    cb.id = "uptimeTrack_" + s.id;
    cb.addEventListener("change", function () { saveUptimeSettings(); });
    const span = document.createElement("span");
    span.textContent = s.label || s.id;
    if (s.url) {
      const small = document.createElement("small");
      small.style.opacity = ".6";
      let host_ = s.url;
      try { host_ = new URL(s.url).hostname; } catch (e) { }
      small.textContent = " " + host_;
      span.appendChild(small);
    }
    row.appendChild(cb);
    row.appendChild(span);
    host.appendChild(row);
  });
}

async function loadUptimeSettings() {
  try {
    const resp = await fetch("/api/uptime/status");
    const data = await resp.json();
    const en = document.getElementById("uptimeEnabled");
    if (en) en.checked = !!data.enabled;
    const iv = document.getElementById("uptimeInterval");
    if (iv) iv.value = Math.max(1, Math.round((data.interval || 300) / 60));
    const rt = document.getElementById("uptimeRetention");
    if (rt) rt.value = data.retention_days || 7;
    const to = document.getElementById("uptimeTimeout");
    if (to) to.value = data.timeout || 15;
    const ft = document.getElementById("uptimeFailureThreshold");
    if (ft) ft.value = data.failure_threshold || 2;
    const ug = document.getElementById("uptimeUseGet");
    if (ug) ug.checked = !!data.use_get;
    const trackedMap = {};
    (data.sources || []).forEach(function (s) { trackedMap[s.id] = !!s.tracked; });
    // Rows for module-registered sites first, so the loop below finds their
    // checkboxes. Built-ins that the monitor does not report keep their
    // static row (and their default), hence the union rather than a replace.
    _renderThirdpartyUptimeTracks(data.sources);
    _UPTIME_SOURCES = _UPTIME_BUILTIN_SOURCES.slice();
    (data.sources || []).forEach(function (s) {
      if (s && s.id && _UPTIME_SOURCES.indexOf(s.id) === -1) _UPTIME_SOURCES.push(s.id);
    });
    _UPTIME_SOURCES.forEach(function (sid) {
      const cb = document.getElementById("uptimeTrack_" + sid);
      if (cb) cb.checked = trackedMap[sid] !== undefined ? trackedMap[sid] : (sid !== "hanime");
    });
    _applyUptimeDomains(data.sources);
    _applyUptimeState();
  } catch (e) {}
}

// Replace the domain shown next to a built-in tracking checkbox with the one
// the monitor is actually probing. Only sources whose domain rotates carry a
// [data-uptime-domain] element (MegaKino today) -- everything else keeps the
// static label from the template. textContent, never innerHTML: the domain
// originates from the remote feed in mediaforge/domain_resolver.py.
function _applyUptimeDomains(sources) {
  (sources || []).forEach(function (s) {
    if (!s || !s.id || !s.url) return;
    const el = document.querySelector('[data-uptime-domain="' + CSS.escape(s.id) + '"]');
    if (!el) return;
    try {
      el.textContent = new URL(s.url).hostname;
    } catch (e) {
      /* Malformed URL: keep the template's label. */
    }
  });
}

function _applyUptimeState() {
  const on = !!document.getElementById("uptimeEnabled")?.checked;
  const cfg = document.getElementById("uptimeConfig");
  if (cfg) cfg.style.display = on ? "" : "none";
}

async function saveUptimeSettings(reload) {
  const on = !!document.getElementById("uptimeEnabled")?.checked;
  const intervalMin = Math.max(1, parseInt(document.getElementById("uptimeInterval")?.value || "5", 10) || 5);
  const retention = Math.min(7, Math.max(1, parseInt(document.getElementById("uptimeRetention")?.value || "7", 10) || 7));
  const timeout = Math.min(120, Math.max(5, parseInt(document.getElementById("uptimeTimeout")?.value || "15", 10) || 15));
  const failureThreshold = Math.min(10, Math.max(1, parseInt(document.getElementById("uptimeFailureThreshold")?.value || "2", 10) || 2));
  const useGet = !!document.getElementById("uptimeUseGet")?.checked;
  const tracked = {};
  _UPTIME_SOURCES.forEach(function (sid) {
    const cb = document.getElementById("uptimeTrack_" + sid);
    tracked[sid] = !!(cb && cb.checked);
  });
  _applyUptimeState();
  try {
    const resp = await fetch("/api/settings/uptime", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: on,
        interval: intervalMin * 60,
        retention_days: retention,
        timeout: timeout,
        failure_threshold: failureThreshold,
        use_get: useGet,
        tracked: tracked,
      }),
    });
    const data = await resp.json();
    if (data.error) { showToast(data.error); return; }
    if (reload) {
      // Reload so the sidebar UpTime entry appears/disappears immediately.
      setTimeout(function () { location.reload(); }, 250);
    } else {
      showToast(t("UpTime gespeichert", "UpTime saved"));
    }
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}


document.addEventListener("DOMContentLoaded", () => {

  loadIntegrations();
  loadSeerrAuto();
  loadSyncplaySettings();
  loadUptimeSettings();
  loadCineinfoSettings();
  loadCrunchyrollSettings();
  loadFernsehserienSettings();
  loadMediaplayerSettings();
  loadMediascanSettings();
  loadJellyfinNfoSettings();
  loadOpenSubtitlesSettings();
  loadComicvineSettings();
  // loadThirdpartyToggles() and restoreIntegCollapse() now run on their own
  // from static/extension_cards.js — see the <script> tag in
  // integrations.html.
});

// ===== Fernsehserien.de =====
async function loadFernsehserienSettings() {
  try {
    const data = await _getSettings();
    const d = data.fernsehserien || {};
    const chk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = v; };

    chk("fsEnabled", d.enabled === "1");
    chk("fsShowProviders", d.show_providers !== "0");
    _applyFernsehserienState();
  } catch (e) {
    showToast(t("Fernsehserien-Einstellungen konnten nicht geladen werden: ", "Fernsehserien settings could not be loaded: ") + e.message);
  }
}

function _applyFernsehserienState() {
  const enabled = !!document.getElementById("fsEnabled")?.checked;
  ["fsShowProviders", "fsTestBtn"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
}

// Persist the toggle-style options immediately on change.
async function saveFernsehserienOptions() {
  _applyFernsehserienState();
  const body = {
    enabled:        document.getElementById("fsEnabled")?.checked ? "1" : "0",
    show_providers: document.getElementById("fsShowProviders")?.checked ? "1" : "0",
  };
  try {
    await fetch("/api/settings/fernsehserien", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch (e) { /* silent */ }
}

async function testFernsehserien(btn) {
  const result = document.getElementById("fsTestResult");
  if (btn) { btn.disabled = true; btn.textContent = t("Teste…", "Testing…"); }
  try {
    const resp = await fetch("/api/settings/fernsehserien/test", { method: "POST" });
    const d = await resp.json();
    if (result) {
      result.style.display = "block";
      if (d.ok) {
        const msg = t("✓ Scraper funktioniert", "✓ Scraper working") + (d.title ? " · " + d.title : "");
        result.textContent = msg;
        result.style.color = "var(--success, #2ecc71)";
        showToast(msg, "success");
      } else {
        const map = {
          library_unavailable: t("✗ Fernsehserien-Bibliothek nicht verfügbar (beautifulsoup4 fehlt?)", "✗ Fernsehserien library unavailable (beautifulsoup4 missing?)"),
          request_failed: t("✗ Seite konnte nicht geladen werden", "✗ Could not load page"),
        };
        const errMsg = map[d.error] || t("✗ Test fehlgeschlagen", "✗ Test failed");
        result.textContent = errMsg;
        result.style.color = "var(--danger, #e74c3c)";
        showToast(errMsg, "error");
      }
    }
  } catch (e) {
    if (result) {
      result.style.display = "block";
      result.textContent = t("✗ Fehler: " + e.message, "✗ Error: " + e.message);
      result.style.color = "var(--danger, #e74c3c)";
    }
  } finally {
    if (btn) {
      setTimeout(() => { btn.disabled = false; btn.textContent = t("Verbindung testen", "Test connection"); _applyFernsehserienState(); }, 300);
    }
  }
}


// ===== Mediaplayer (Jellyfin / Plex) =====
async function loadMediaplayerSettings() {
  try {
    const r = await fetch("/api/settings/mediaplayer");
    const d = await r.json();
    const typeEl = document.getElementById("mediaplayerType");
    if (typeEl) typeEl.value = d.type || "";

    // Jellyfin fields
    const jfUrl = document.getElementById("mediaplayerUrl");
    const jfKey = document.getElementById("mediaplayerApikey");
    const jfSsl = document.getElementById("mediaplayerSsl");
    if (jfUrl) jfUrl.value = _stripScheme(d.url || "");
    if (jfKey) jfKey.value = d.apikey || "";
    if (jfSsl) jfSsl.checked = (d.url || "").startsWith("https://");

    // Plex fields
    const plexUrl = document.getElementById("mediaplayerPlexUrl");
    const plexSect = document.getElementById("mediaplayerPlexSectionId");
    const plexSsl = document.getElementById("mediaplayerPlexSsl");
    if (plexUrl) plexUrl.value = _stripScheme(d.plex_url || "");
    if (plexSect) plexSect.value = d.plex_section || "";
    if (plexSsl) plexSsl.checked = (d.plex_url || "").startsWith("https://");

    // Plex token badge
    _updatePlexTokenBadge(d.has_token, d.apikey);

    onMediaplayerTypeChange();

    // If Plex is configured with a token, pre-load libraries and restore selection
    if (d.type === "plex" && d.has_token) {
      // Store saved ID on select element so loadPlexLibraries can restore it
      const libSel = document.getElementById("mediaplayerPlexSectionId");
      if (libSel) libSel.dataset.saved = d.plex_section || "";
      loadPlexLibraries(d.plex_section || "");
    }
  } catch (e) { /* ignore */ }
}

function _updatePlexTokenBadge(hasToken, token) {
  const badge = document.getElementById("plexTokenBadge");
  if (!badge) return;
  if (hasToken) {
    // The API reports a stored token as "***" instead of the value, so there
    // is usually nothing left to mask -- only show a preview when a real
    // token was passed in (e.g. right after the Plex PIN flow).
    const real = token && token !== "***" && token.length >= 8;
    const masked = real ? " (" + token.slice(0, 4) + "••••" + token.slice(-4) + ")" : "";
    badge.textContent = t("✓ Token gespeichert","✓ Token saved") + masked;
    badge.style.background = "rgba(34,197,94,.12)";
    badge.style.color = "#4ade80";
    badge.style.border = "1px solid rgba(34,197,94,.3)";
  } else {
    badge.textContent = t("Kein Token gespeichert", "No token saved");
    badge.style.background = "rgba(148,163,184,.12)";
    badge.style.color = "var(--text-secondary)";
    badge.style.border = "1px solid var(--border)";
  }
}

function onMediaplayerTypeChange() {
  const svc = (document.getElementById("mediaplayerType")?.value || "");
  const jfFields = document.getElementById("mediaplayerJellyfinFields");
  const plexFields = document.getElementById("mediaplayerPlexFields");
  if (jfFields) jfFields.style.display = svc === "jellyfin" ? "block" : "none";
  if (plexFields) plexFields.style.display = svc === "plex" ? "block" : "none";
}


function _normalizeUrl(raw, useSSL) {
  raw = (raw || "").trim().replace(/\/+$/, "");
  // Strip any existing scheme first
  raw = raw.replace(/^https?:\/\//i, "");
  if (!raw) return "";
  return (useSSL ? "https://" : "http://") + raw;
}

// Strip scheme for display in the input field
function _stripScheme(url) {
  return (url || "").replace(/^https?:\/\//i, "");
}

async function saveMediaplayerSettings() {
  const svc = document.getElementById("mediaplayerType")?.value || "";
  const body = { type: svc };

  if (svc === "jellyfin") {
    const jfSslOn = document.getElementById("mediaplayerSsl")?.checked || false;
    body.url = _normalizeUrl(document.getElementById("mediaplayerUrl")?.value || "", jfSslOn);
    body.apikey = document.getElementById("mediaplayerApikey")?.value || "";
  } else if (svc === "plex") {
    const plexSslOn = document.getElementById("mediaplayerPlexSsl")?.checked || false;
    body.plex_url = _normalizeUrl(document.getElementById("mediaplayerPlexUrl")?.value || "", plexSslOn);
    const libSel = document.getElementById("mediaplayerPlexSectionId");
    body.plex_section = libSel ? libSel.value : "";
    // token is already saved by the OAuth poll – don't overwrite with empty
    const hiddenKey = document.getElementById("mediaplayerPlexApikey");
    if (hiddenKey && hiddenKey.value) body.apikey = hiddenKey.value;
  }

  try {
    const r = await fetch("/api/settings/mediaplayer", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (d.ok) showToast(t("Mediaplayer-Einstellungen gespeichert", "Mediaplayer settings saved"));
    else showToast(d.error || t("Fehler beim Speichern", "Error saving"));
  } catch (e) { showToast(t("Fehler: " + e.message, "Error: " + e.message)); }
}

// ── Plex OAuth popup ────────────────────────────────────────────────────────
let _plexPollInterval = null;

async function startPlexOAuth() {
  const btn = document.getElementById("plexLoginBtn");
  const status = document.getElementById("plexOAuthStatus");
  if (btn) btn.disabled = true;
  if (status) { status.style.display = "inline"; status.textContent = t("Verbinde mit Plex…", "Connecting to Plex…"); }

  try {
    // Step 1: create pin via backend proxy
    const r = await fetch("/api/settings/mediaplayer/plex-pin", { method: "POST" });
    const d = await r.json();
    if (!d.ok) { _plexOAuthError(d.error || t("Pin-Erstellung fehlgeschlagen", "Pin creation failed")); return; }

    // Step 2: open auth popup
    const popup = window.open(d.auth_url, "plex_auth",
      "width=800,height=700,scrollbars=yes,resizable=yes");
    if (!popup) { _plexOAuthError(t("Popup wurde blockiert – bitte Popup-Blocker deaktivieren", "Popup blocked - please disable popup blocker")); return; }

    if (status) status.textContent = t("Warte auf Plex-Login…", "Waiting for Plex login…");

    // Step 3: poll backend for token
    let attempts = 0;
    _plexPollInterval = setInterval(async () => {
      attempts++;
      if (attempts > 60) {   // 2 min timeout
        clearInterval(_plexPollInterval);
        _plexOAuthError(t("Timeout – bitte erneut versuchen", "Timeout - please try again"));
        if (!popup.closed) popup.close();
        if (btn) btn.disabled = false;
        return;
      }
      try {
        const pr = await fetch("/api/settings/mediaplayer/plex-pin/" + d.id);
        const pd = await pr.json();
        if (pd.ok && pd.authorized && pd.token) {
          clearInterval(_plexPollInterval);
          if (!popup.closed) popup.close();
          // Store token in hidden field + update badge
          const hiddenKey = document.getElementById("mediaplayerPlexApikey");
          if (hiddenKey) hiddenKey.value = pd.token;
          _updatePlexTokenBadge(true, pd.token);
          if (status) { status.style.display = "none"; }
          if (btn) btn.disabled = false;
          showToast(t("\u2713 Plex-Anmeldung erfolgreich!", "\u2713 Plex login successful!"));
          // Auto-save then load libraries
          await saveMediaplayerSettings();
          await loadPlexLibraries();
        }
      } catch (_) { }
    }, 2000);

  } catch (e) {
    _plexOAuthError(e.message);
  }
}

function _plexOAuthError(msg) {
  if (_plexPollInterval) { clearInterval(_plexPollInterval); _plexPollInterval = null; }
  const btn = document.getElementById("plexLoginBtn");
  const status = document.getElementById("plexOAuthStatus");
  if (btn) btn.disabled = false;
  if (status) { status.style.display = "inline"; status.style.color = "#f87171"; status.textContent = "\u2717 " + msg; }
}


// ── SSL toggle ↔ URL input sync ─────────────────────────────────────────────
function onJfSslToggle() {
  // Just visual feedback – actual scheme applied on save
  const url = document.getElementById("mediaplayerUrl");
  if (url) url.placeholder = document.getElementById("mediaplayerSsl")?.checked
    ? "192.168.1.100:8096  (https)"
    : "192.168.1.100:8096";
}
function onPlexSslToggle() {
  const url = document.getElementById("mediaplayerPlexUrl");
  if (url) url.placeholder = document.getElementById("mediaplayerPlexSsl")?.checked
    ? "192.168.1.100:32400  (https)"
    : "192.168.1.100:32400";
}
// Auto-detect scheme if user pastes a full URL with http(s)://
function onJfUrlInput() {
  const url = document.getElementById("mediaplayerUrl");
  const ssl = document.getElementById("mediaplayerSsl");
  if (!url || !ssl) return;
  if (/^https:\/\//i.test(url.value)) { ssl.checked = true; url.value = url.value.replace(/^https:\/\//i, ""); }
  else if (/^http:\/\//i.test(url.value)) { ssl.checked = false; url.value = url.value.replace(/^http:\/\//i, ""); }
}
function onPlexUrlInput() {
  const url = document.getElementById("mediaplayerPlexUrl");
  const ssl = document.getElementById("mediaplayerPlexSsl");
  if (!url || !ssl) return;
  if (/^https:\/\//i.test(url.value)) { ssl.checked = true; url.value = url.value.replace(/^https:\/\//i, ""); }
  else if (/^http:\/\//i.test(url.value)) { ssl.checked = false; url.value = url.value.replace(/^http:\/\//i, ""); }
}
// ── Plex library loader ────────────────────────────────────────────────────
async function loadPlexLibraries(selectedId) {
  const sel = document.getElementById("mediaplayerPlexSectionId");
  const btn = document.getElementById("plexLibLoadBtn");
  if (!sel) return;

  if (btn) { btn.disabled = true; btn.textContent = "…"; }

  try {
    const r = await fetch("/api/settings/mediaplayer/plex-libraries");
    const d = await r.json();

    // Keep "Alle scannen" as first option
    while (sel.options.length > 1) sel.remove(1);

    if (d.ok && d.libraries && d.libraries.length) {
      d.libraries.forEach(lib => {
        const o = document.createElement("option");
        o.value = lib.id;
        o.textContent = lib.title + (lib.type ? "  (" + lib.type + ")" : "");
        sel.appendChild(o);
      });
      // Restore saved selection
      const saved = selectedId !== undefined ? selectedId : sel.dataset.saved || "";
      if (saved) sel.value = saved;
    } else if (!d.ok) {
      showToast(t("Bibliotheken: " + (d.error || "Fehler"), "Libraries: " + (d.error || "Error")));
    }
  } catch (e) {
    showToast(t("Bibliotheken konnten nicht geladen werden", "Libraries could not be loaded"));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = t("↻ Laden", "↻ Load"); }
  }
}

// ── Connection test ─────────────────────────────────────────────────────────
async function triggerMediaScan() {
  const btns = ["mediaplayerScanBtn", "mediaplayerScanBtn2"]
    .map(id => document.getElementById(id)).filter(Boolean);
  const toast = msg => { if (typeof showToast === "function") showToast(msg); };
  const setBtns = label => btns.forEach(b => { b.textContent = label; });
  const TIMEOUT_MS = 10 * 60 * 1000; // 10 min max
  const POLL_MS = 2000;
  const NO_SCAN_MAX = 5 * 60 * 1000; // if never seen scanning=true after 5 min, warn

  btns.forEach(b => b.disabled = true);
  setBtns(t("Wird ausgelöst…", "Triggering…"));

  // 1. Trigger scan
  try {
    const r = await fetch("/api/settings/mediaplayer/scan", { method: "POST" });
    const d = await r.json();
    if (!d.ok) {
      toast("✗ " + (d.error || t("Fehler beim Auslösen", "Error triggering scan")));
      btns.forEach(b => b.disabled = false);
      setBtns(t("Mediascan testen", "Test media scan"));
      return;
    }
    console.debug(t("[MediaScan] Scan ausgelöst:","[MediaScan] Scan triggered:") + d.message);
  } catch (e) {
    toast("✗ " + e.message);
    btns.forEach(b => b.disabled = false);
    setBtns(t("Mediascan testen", "Test media scan"));
    return;
  }

  // 2. Poll until server reports scanning=true (started), then scanning=false (done)
  setBtns(t("Scan läuft…", "Scan running…"));
  const deadline = Date.now() + TIMEOUT_MS;
  const noScanLimit = Date.now() + NO_SCAN_MAX;
  let seenScanning = false;

  const poll = async () => {
    if (Date.now() > deadline) {
      console.warn(t("[MediaScan] Timeout nach 10 min", "[MediaScan] Timeout after 10 min"));
      toast(t("⚠ Scan-Timeout – möglicherweise läuft er noch im Hintergrund", "⚠ Scan timeout – it may still be running in the background"));
      btns.forEach(b => b.disabled = false);
      setBtns(t("Mediascan testen", "Test media scan"));
      return;
    }
    try {
      const r = await fetch("/api/settings/mediaplayer/scan-status");
      const d = await r.json();
      console.debug(t("[MediaScan] Status:","[MediaScan] Status:"), d);
      if (d.scanning) {
        seenScanning = true;
        setTimeout(poll, POLL_MS);
      } else if (seenScanning) {
        console.debug(t("[MediaScan] Abgeschlossen", "[MediaScan] Completed"));
        toast(t("✓ Mediascan abgeschlossen", "✓ Media scan completed"));
        btns.forEach(b => b.disabled = false);
        setBtns(t("Mediascan testen", "Test media scan"));
      } else if (Date.now() > noScanLimit) {
        // Never saw scanning=true after 20s — something may be wrong
        console.warn(t("[MediaScan] Kein Scan erkannt nach 20s – prüfe Plex/Jellyfin manuell", "[MediaScan] No scan detected after 20s - check Plex/Jellyfin manually"));
        toast(t("⚠ Kein aktiver Scan erkannt – prüfe ob Plex/Jellyfin scant", "⚠ No active scan detected - check if Plex/Jellyfin is scanning"));
        btns.forEach(b => b.disabled = false);
        setBtns(t("Mediascan testen", "Test media scan"));
      } else {
        // Not scanning yet — give it more time to start
        setTimeout(poll, POLL_MS);
      }
    } catch (e) {
      console.warn(t("[MediaScan] Poll-Fehler:","[MediaScan] Poll-Error:"), e.message);
      setTimeout(poll, POLL_MS);
    }
  };

  setTimeout(poll, 1500); // short delay to let server start the scan
}


async function testMediaplayerConnection() {
  const svc = document.getElementById("mediaplayerType")?.value || "";
  const resultId = svc === "plex" ? "mediaplayerTestResult2" : "mediaplayerTestResult";
  const btnId = svc === "plex" ? "mediaplayerTestBtn2" : "mediaplayerTestBtn";
  const btn = document.getElementById(btnId);
  const result = document.getElementById(resultId);
  if (btn) btn.disabled = true;
  if (result) { result.style.display = "none"; result.textContent = ""; }
  try {
    await saveMediaplayerSettings();
    const r = await fetch("/api/settings/mediaplayer/test", { method: "POST" });
    const d = await r.json();
    if (result) {
      result.style.display = "block";
      result.style.background = d.ok ? "rgba(34,197,94,.12)" : "rgba(239,68,68,.12)";
      result.style.color = d.ok ? "#4ade80" : "#f87171";
      result.style.border = "1px solid " + (d.ok ? "rgba(34,197,94,.3)" : "rgba(239,68,68,.3)");
      result.textContent = d.ok
        ? t("\u2713 Verbunden mit: " + (d.name || "Server"), "\u2713 Connected to: " + (d.name || "Server"))
        : t("\u2717 " + (d.error || "Verbindung fehlgeschlagen"), "\u2717 " + (d.error || "Connection failed"));
    }
  } catch (e) {
    if (result) {
      result.style.display = "block";
      result.style.color = "#f87171";
      result.textContent = "\u2717 " + e.message;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}


// ===== MediaScan =====

let _mediascanPollTimer  = null;
async function loadMediascanSettings() {
  try {
    const resp = await fetch("/api/settings/mediascan");
    const d    = await resp.json();

    const enabledEl = document.getElementById("mediascanEnabled");
    const sourceEl  = document.getElementById("mediascanSource");
    if (enabledEl) enabledEl.checked = !!d.enabled;
    if (sourceEl && d.source) sourceEl.value = d.source;

    // Jellyfin fields
    const jfUrl    = document.getElementById("mediascanJfUrl");
    const jfKey    = document.getElementById("mediascanJfApikey");
    const jfSsl    = document.getElementById("mediascanJfSsl");
    if (jfUrl) jfUrl.value     = d.jf_url    || "";
    if (jfKey) jfKey.value     = d.jf_apikey || "";
    if (jfSsl) jfSsl.checked   = !!d.jf_ssl;

    // Plex fields
    const plexUrl  = document.getElementById("mediascanPlexUrl");
    const plexSsl  = document.getElementById("mediascanPlexSsl");
    const plexSect = document.getElementById("mediascanPlexSection");
    if (plexUrl)  plexUrl.value  = d.plex_url     || "";
    if (plexSsl)  plexSsl.checked = !!d.plex_ssl;
    if (plexSect) plexSect.dataset.saved = d.plex_section || "";

    _updateMsPlexTokenBadge(d.has_plex_token, d.plex_token_masked);
    _applyMediascanUI(d);
    _updateMediascanStatusUI(d);

    // Restore Plex library list if token present
    if (d.source === "plex" && d.has_plex_token) loadMsPlexLibraries(d.plex_section || "");

    // If a scan is running (started before user navigated away) keep polling
    if (d.scan_running) _startMediascanPoll();
  } catch (e) { /* best-effort */ }
}

function _updateMsPlexTokenBadge(hasToken, masked) {
  const badge = document.getElementById("msPlexTokenBadge");
  if (!badge) return;
  if (hasToken) {
    badge.textContent = t("✓ Token gespeichert (" + (masked || "••••") + ")", "✓ Token saved (" + (masked || "••••") + ")");
    badge.style.background = "rgba(34,197,94,.12)";
    badge.style.color = "#4ade80";
    badge.style.border = "1px solid rgba(34,197,94,.3)";
  } else {
    badge.textContent = t("Kein Token gespeichert", "No token saved");
    badge.style.background = "rgba(148,163,184,.12)";
    badge.style.color = "var(--text-secondary)";
    badge.style.border = "1px solid var(--border)";
  }
}

function onMediascanToggle() {
  const en = document.getElementById("mediascanEnabled")?.checked;
  const fields = document.getElementById("mediascanFields");
  if (fields) fields.style.display = en ? "block" : "none";
  saveMediascanSettings();
}

function onMediascanSourceChange() {
  const source = document.getElementById("mediascanSource")?.value || "";
  document.getElementById("mediascanJellyfinFields").style.display = source === "jellyfin" ? "block" : "none";
  document.getElementById("mediascanPlexFields").style.display     = source === "plex"     ? "block" : "none";
  saveMediascanSettings();
}

function _applyMediascanUI(d) {
  const en     = !!d.enabled;
  const source = d.source || "";
  const fields = document.getElementById("mediascanFields");
  if (fields) fields.style.display = en ? "block" : "none";

  // Show/hide source-specific fields
  const jfF   = document.getElementById("mediascanJellyfinFields");
  const plexF = document.getElementById("mediascanPlexFields");
  if (jfF)   jfF.style.display   = source === "jellyfin" ? "block" : "none";
  if (plexF) plexF.style.display = source === "plex"     ? "block" : "none";

  // TMDB warning
  const warn = document.getElementById("mediascanNoTmdbWarn");
  if (warn) warn.style.display = en && source && source !== "folders" && !d.has_tmdb ? "block" : "none";

  // Status card
  const card = document.getElementById("mediascanStatusCard");
  if (card) card.style.display = en && source && source !== "folders" ? "block" : "none";
}

function _formatRelTime(ts) {
  if (!ts) return "—";
  const diff = Math.round((Date.now() / 1000) - ts);
  if (diff < 60)  return t("Gerade eben", "Just now");
  if (diff < 3600) {
    const mins = Math.round(diff / 60);
    return t(`vor ${mins} Min.`, `${mins} min ago`);
  }
  if (diff < 86400) {
    const hours = Math.round(diff / 3600);
    return t(`vor ${hours} Std.`, `${hours} h ago`);
  }
  const days = Math.round(diff / 86400);
  return t(`vor ${days} Tag(en)`, `${days} day(s) ago`);
}

function _updateMediascanStatusUI(d) {
  const lastEl   = document.getElementById("mediascanLastUpdated");
  const countEl  = document.getElementById("mediascanCount");
  const statusEl = document.getElementById("mediascanScanStatus");
  const progWrap = document.getElementById("mediascanProgressWrap");
  const progBar  = document.getElementById("mediascanProgressBar");
  const progText = document.getElementById("mediascanProgressText");
  const progPct  = document.getElementById("mediascanProgressPct");
  const refreshBtn = document.getElementById("mediascanRefreshBtn");

  if (lastEl)  lastEl.textContent  = _formatRelTime(d.last_updated || d.scan_finished);
  if (countEl) countEl.textContent = d.cached_count !== undefined ? `${d.cached_count} ${t("Einträge", "Entries")}` : (d.count ? `${d.count} ${t("Einträge", "Entries")}` : "—");

  if (d.scan_running || d.running) {
    // Show progress
    if (progWrap) progWrap.style.display = "block";
    if (statusEl) statusEl.textContent = t("Scan läuft…", "Scan running…");
    if (refreshBtn) { refreshBtn.disabled = true; refreshBtn.textContent = t("Scan läuft…", "Scan running…"); }

    const total = d.scan_total || d.total || 0;
    const done  = d.scan_count || d.count || 0;
    if (total > 0) {
      const pct = Math.min(100, Math.round((done / total) * 100));
      if (progBar) { progBar.classList.remove("indeterminate"); progBar.style.width = pct + "%"; }
      if (progText) progText.textContent = `${done} / ${total} ${t("Einträge", "Entries")}`;
      if (progPct)  progPct.textContent  = pct + "%";
    } else {
      if (progBar) { progBar.classList.add("indeterminate"); progBar.style.width = "40%"; }
      if (progText) progText.textContent = t("Scan läuft…", "Scan running…");
      if (progPct)  progPct.textContent  = "";
    }
  } else {
    // Scan idle
    if (progWrap) progWrap.style.display = "none";
    if (refreshBtn) { refreshBtn.disabled = false; refreshBtn.textContent = t("↻ Mediathek jetzt aktualisieren", "↻ Update library now"); }

    if (d.scan_error || d.error) {
      if (statusEl) {
        statusEl.textContent = t("Fehler", "Error");
        statusEl.style.color = "#f87171";
      }
    } else if (d.scan_finished || d.finished_at) {
      if (statusEl) {
        statusEl.textContent = t("Bereit", "Ready");
        statusEl.style.color = "#4ade80";
      }
    } else {
      if (statusEl) { statusEl.textContent = t("Noch kein Scan", "No scan yet"); statusEl.style.color = ""; }
    }
  }
}

// ── URL input helpers ─────────────────────────────────────────────────────
function onMsJfUrlInput() {
  const url = document.getElementById("mediascanJfUrl");
  const ssl = document.getElementById("mediascanJfSsl");
  if (!url || !ssl) return;
  if (/^https:\/\//i.test(url.value)) { ssl.checked = true;  url.value = url.value.replace(/^https:\/\//i, ""); }
  else if (/^http:\/\//i.test(url.value)) { ssl.checked = false; url.value = url.value.replace(/^http:\/\//i, ""); }
}
function onMsPlexUrlInput() {
  const url = document.getElementById("mediascanPlexUrl");
  const ssl = document.getElementById("mediascanPlexSsl");
  if (!url || !ssl) return;
  if (/^https:\/\//i.test(url.value)) { ssl.checked = true;  url.value = url.value.replace(/^https:\/\//i, ""); }
  else if (/^http:\/\//i.test(url.value)) { ssl.checked = false; url.value = url.value.replace(/^http:\/\//i, ""); }
}

async function saveMediascanSettings() {
  const enabled = document.getElementById("mediascanEnabled")?.checked || false;
  const source  = document.getElementById("mediascanSource")?.value    || "";
  const body = { enabled, source };

  if (source === "jellyfin") {
    body.jf_url    = document.getElementById("mediascanJfUrl")?.value    || "";
    body.jf_apikey = document.getElementById("mediascanJfApikey")?.value || "";
    body.jf_ssl    = document.getElementById("mediascanJfSsl")?.checked  || false;
  } else if (source === "plex") {
    body.plex_url     = document.getElementById("mediascanPlexUrl")?.value || "";
    body.plex_ssl     = document.getElementById("mediascanPlexSsl")?.checked || false;
    const sect = document.getElementById("mediascanPlexSection");
    body.plex_section = sect ? sect.value : "";
  }

  try {
    const r = await fetch("/api/settings/mediascan", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await r.json();
    if (d.ok) showToast(t("MediaScan gespeichert", "MediaScan saved"));
    else showToast(d.error || t("Fehler beim Speichern", "Error saving"));
    await loadMediascanSettings();
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}

// ── Plex OAuth (reuses the same backend pin endpoints as Mediaplayer) ──────
let _msPollInterval = null;

async function startMsPlexOAuth() {
  const btn    = document.getElementById("msPlexLoginBtn");
  const status = document.getElementById("msPlexOAuthStatus");
  if (btn) btn.disabled = true;
  if (status) { status.style.display = "inline"; status.textContent = t("Verbinde mit Plex…", "Connecting to Plex…"); }
  try {
    const r = await fetch("/api/settings/mediaplayer/plex-pin", { method: "POST" });
    const d = await r.json();
    if (!d.ok) { _msPlexOAuthError(d.error || t("Pin-Erstellung fehlgeschlagen", "Pin creation failed")); return; }
    const popup = window.open(d.auth_url, "plex_auth_ms", "width=800,height=700,scrollbars=yes,resizable=yes");
    if (!popup) { _msPlexOAuthError(t("Popup blockiert — bitte Popup-Blocker deaktivieren", "Popup blocked - please disable popup blocker")); return; }
    if (status) status.textContent = t("Warte auf Plex-Login…", "Waiting for Plex login…");
    let attempts = 0;
    _msPollInterval = setInterval(async () => {
      attempts++;
      if (attempts > 60) {
        clearInterval(_msPollInterval);
        _msPlexOAuthError("Timeout");
        if (!popup.closed) popup.close();
        if (btn) btn.disabled = false;
        return;
      }
      try {
        const pr = await fetch("/api/settings/mediaplayer/plex-pin/" + d.id);
        const pd = await pr.json();
        if (pd.ok && pd.authorized && pd.token) {
          clearInterval(_msPollInterval);
          if (!popup.closed) popup.close();
          _updateMsPlexTokenBadge(true, pd.token.slice(0,4) + "••••" + pd.token.slice(-4));
          if (status) status.style.display = "none";
          if (btn) btn.disabled = false;
          showToast(t("✓ Plex-Anmeldung erfolgreich!", "✓ Plex login successful!"));
          await saveMediascanSettings();
          await loadMsPlexLibraries();
        }
      } catch (_) {}
    }, 2000);
  } catch (e) { _msPlexOAuthError(e.message); }
}

function _msPlexOAuthError(msg) {
  if (_msPollInterval) { clearInterval(_msPollInterval); _msPollInterval = null; }
  const btn    = document.getElementById("msPlexLoginBtn");
  const status = document.getElementById("msPlexOAuthStatus");
  if (btn) btn.disabled = false;
  if (status) { status.style.display = "inline"; status.style.color = "#f87171"; status.textContent = "✗ " + msg; }
}

async function loadMsPlexLibraries(selectedId) {
  const sel = document.getElementById("mediascanPlexSection");
  const btn = document.getElementById("msPlexLibLoadBtn");
  if (!sel) return;
  if (btn) { btn.disabled = true; btn.textContent = "…"; }
  try {
    const r = await fetch("/api/settings/mediascan/plex-libraries");
    const d = await r.json();
    while (sel.options.length > 1) sel.remove(1);
    if (d.ok && d.libraries && d.libraries.length) {
      d.libraries.forEach(lib => {
        const o = document.createElement("option");
        o.value = lib.id;
        o.textContent = lib.title + (lib.type ? "  (" + lib.type + ")" : "");
        sel.appendChild(o);
      });
      const saved = selectedId !== undefined ? selectedId : sel.dataset.saved || "";
      if (saved) sel.value = saved;
    } else if (!d.ok) {
      showToast(t("Bibliotheken: " + (d.error || "Fehler"), "Libraries: " + (d.error || "Error")));
    }
  } catch (e) {
    showToast(t("Bibliotheken konnten nicht geladen werden", "Could not load libraries"));
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = t("↻ Laden", "↻ Load"); }
  }
}

async function triggerMediascanRefresh() {
  const btn = document.getElementById("mediascanRefreshBtn");
  if (btn) { btn.disabled = true; btn.textContent = t("Wird gestartet…", "Starting…"); }

  try {
    const r = await fetch("/api/settings/mediascan/refresh", { method: "POST" });
    const d = await r.json();
    if (!d.ok) {
      showToast("✗ " + (d.error || t("Fehler beim Starten", "Error while starting")), "error");
      if (btn) { btn.disabled = false; btn.textContent = t("↻ Mediathek jetzt aktualisieren", "↻ Update library now"); }
      return;
    }
    showToast(t("Scan gestartet…", "Scan started…"));
    _startMediascanPoll();
  } catch (e) {
    showToast(t("Fehler: " + e.message, "Error: " + e.message), "error");
    if (btn) { btn.disabled = false; btn.textContent = t("↻ Mediathek jetzt aktualisieren", "↻ Update library now"); }
  }
}

function _startMediascanPoll() {
  if (_mediascanPollTimer) clearInterval(_mediascanPollTimer);
  _mediascanPollTimer = setInterval(async () => {
    try {
      const r = await fetch("/api/settings/mediascan/status");
      const d = await r.json();
      _updateMediascanStatusUI(d);
      if (!d.running) {
        clearInterval(_mediascanPollTimer);
        _mediascanPollTimer = null;
        if (d.error) showToast("✗ " + (d.error || t("Scan fehlgeschlagen", "Scan failed")), "error");
        else showToast("✓ " + t("Mediathek aktualisiert — " + (d.cached_count || d.count || 0) + " Einträge", "Media library updated — " + (d.cached_count || d.count || 0) + " entries"));
        // Update last-updated display
        const lastEl = document.getElementById("mediascanLastUpdated");
        if (lastEl) lastEl.textContent = _formatRelTime(d.last_updated || d.finished_at);
        const countEl = document.getElementById("mediascanCount");
        if (countEl) countEl.textContent = (d.cached_count || d.count || 0) + t(" Einträge", " Entries");
      }
    } catch (_) { /* network hiccup — keep polling */ }
  }, 1500);
}

// ─── CineInfo source order ───────────────────────────────────────────────
// One list, answering one question: which source gets to speak first about a
// title. It holds two kinds of entry, and each backend consumer reads only
// the prefix it owns and ignores the rest:
//
//   "tmdb" / "crunchyroll" / "fernsehserien"  built-in provider pills
//   "ext:<name>"                              a module's own pill, registered
//                                             via registerProviderPill()
//                                             (app.js / provider_pill_script)
//   "ci:<source id>"                          a module's CineInfo data source
//                                             (web/cineinfo/registry.py)
//
// A pill decides which badge a card shows; a CineInfo source fills the data
// fields behind it, and its position decides who wins a field two sources both
// know. Different mechanisms, same user-facing question, so they share a list
// and each row says which kind it is.
//
// Both kinds are discovered live — pills from window._providerPillResolvers,
// CineInfo sources from the settings payload's cineinfo_sources — so a newly
// installed module shows up here without any code change. The saved order is a
// preference, not a whitelist: an entry the saved order doesn't mention is
// still used, just after the ones that are listed (see app.js's _pillSources()
// and registry.get_sources()).
const _PILL_BUILTIN_LABELS = {
  tmdb: "TMDB",
  crunchyroll: "Crunchyroll",
  fernsehserien: "Fernsehserien.de",
};

let _pillOrder = [];
// [{id, order_id, label, module_name, supports_bulk}] from the settings GET.
let _cineinfoSources = [];

function _cineinfoSourceFor(id) {
  return _cineinfoSources.find(s => s.order_id === id) || null;
}

function _pillLabel(id) {
  if (_PILL_BUILTIN_LABELS[id]) return _PILL_BUILTIN_LABELS[id];
  const src = _cineinfoSourceFor(id);
  if (src) return src.label || src.id;
  return id.startsWith("ext:") ? id.slice(4) : id;
}

function _isModulePillId(id) {
  return id.startsWith("ext:") || id.startsWith("ci:");
}

// Labels and module names in these rows come from a third-party folder's own
// constants (CineInfoSource.label, MODULE_NAME, the name passed to
// registerProviderPill()) and are written into innerHTML below, so they are
// escaped rather than trusted. The ids themselves are already safe -- they are
// filtered against _knownPillIds() before anything renders.
function _pillEsc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// Tooltip for the Module badge: which module the row comes from, and which of
// the two mechanisms it is — a provider pill (the badge on the card) or a
// CineInfo source (the data behind it).
function _pillRowHint(id) {
  const src = _cineinfoSourceFor(id);
  const kind = src
    ? t("CineInfo-Quelle", "CineInfo source")
    : t("Provider-Pill", "Provider pill");
  const name = src && src.module_name;
  return name ? kind + " · " + name : kind;
}

function _knownPillIds() {
  const ext = (window._providerPillResolvers || []).map(e => "ext:" + e.name);
  const ci = _cineinfoSources.map(s => s.order_id);
  return ["tmdb", "crunchyroll", "fernsehserien"].concat(ext).concat(ci);
}

function _loadPillOrder(raw, sources) {
  // Never trust these two for anything but lookup: everything that reaches the
  // DOM below is filtered against `known` first, so a bogus id in the saved
  // setting can neither render nor end up in an onclick handler.
  _cineinfoSources = Array.isArray(sources) ? sources.filter(s => s && s.order_id) : [];
  const known = _knownPillIds();
  const configured = String(raw || "")
    .split(",")
    .map(s => s.trim())
    .filter(s => s && known.indexOf(s) !== -1);
  _pillOrder = configured.concat(known.filter(id => configured.indexOf(id) === -1));
  _renderPillOrder();
}

function _renderPillOrder() {
  const list = document.getElementById("cineinfoProviderOrderList");
  if (!list) return;
  list.innerHTML = "";
  _pillOrder.forEach((id, idx) => {
    const row = document.createElement("div");
    row.className = "source-order-row";
    row.setAttribute("draggable", "true");
    row.dataset.pill = id;
    row.innerHTML =
      '<span class="source-drag-handle" title="' + t("Ziehen zum Sortieren", "Drag to reorder") + '" aria-hidden="true">' +
        '<svg viewBox="0 0 20 20" width="16" height="16" fill="currentColor"><circle cx="7" cy="5" r="1.5"/><circle cx="13" cy="5" r="1.5"/><circle cx="7" cy="10" r="1.5"/><circle cx="13" cy="10" r="1.5"/><circle cx="7" cy="15" r="1.5"/><circle cx="13" cy="15" r="1.5"/></svg>' +
      '</span>' +
      '<span class="source-badge">' + (idx + 1) + '. ' + _pillEsc(_pillLabel(id)) +
        // "Modul" for anything a module contributed — its own pill (ext:) as
        // well as its CineInfo source (ci:). Deliberately the same badge for
        // both: from here they answer the same question, and which mechanism a
        // row actually is lives in its tooltip rather than in a second badge
        // that would double the visual noise of every module row.
        (_isModulePillId(id)
          ? ' <span class="mirror-active-badge" title="' + _pillEsc(_pillRowHint(id)) + '">' + t("Modul", "Module") + '</span>'
          : '') +
      '</span>' +
      '<div class="source-order-actions">' +
        '<button type="button" class="source-move-btn" title="' + t("Nach oben", "Move up") + '" ' + (idx === 0 ? "disabled" : "") + ' onclick="movePillSource(\'' + id + '\',-1)">' +
          '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"/></svg>' +
        '</button>' +
        '<button type="button" class="source-move-btn" title="' + t("Nach unten", "Move down") + '" ' + (idx === _pillOrder.length - 1 ? "disabled" : "") + ' onclick="movePillSource(\'' + id + '\',1)">' +
          '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>' +
        '</button>' +
      '</div>';
    _attachPillDnd(row);
    list.appendChild(row);
  });
}

let _dragPill = null;
function _attachPillDnd(row) {
  row.addEventListener("dragstart", (e) => {
    _dragPill = row.dataset.pill;
    row.classList.add("dragging");
    try { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", _dragPill); } catch (err) {}
  });
  row.addEventListener("dragend", () => {
    _dragPill = null;
    row.classList.remove("dragging");
    document.querySelectorAll("#cineinfoProviderOrderList .source-order-row.drag-over")
      .forEach(r => r.classList.remove("drag-over"));
  });
  row.addEventListener("dragover", (e) => {
    e.preventDefault();
    try { e.dataTransfer.dropEffect = "move"; } catch (err) {}
    if (row.dataset.pill !== _dragPill) row.classList.add("drag-over");
  });
  row.addEventListener("dragleave", () => row.classList.remove("drag-over"));
  row.addEventListener("drop", (e) => {
    e.preventDefault();
    row.classList.remove("drag-over");
    const target = row.dataset.pill;
    if (!_dragPill || _dragPill === target) return;
    const from = _pillOrder.indexOf(_dragPill);
    const to = _pillOrder.indexOf(target);
    if (from === -1 || to === -1) return;
    _pillOrder.splice(from, 1);
    _pillOrder.splice(to, 0, _dragPill);
    _renderPillOrder();
    _savePillOrder();
  });
}

function movePillSource(id, dir) {
  const i = _pillOrder.indexOf(id);
  const j = i + dir;
  if (i === -1 || j < 0 || j >= _pillOrder.length) return;
  const tmp = _pillOrder[i]; _pillOrder[i] = _pillOrder[j]; _pillOrder[j] = tmp;
  _renderPillOrder();
  _savePillOrder();
}

async function _savePillOrder() {
  try {
    const resp = await fetch("/api/settings/cineinfo", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider_order: _pillOrder.join(",") }),
    });
    const data = await resp.json();
    if (data.error) { showToast(data.error, "error"); return; }
    showToast("✓ " + t("Provider-Reihenfolge gespeichert", "Provider order saved"));
  } catch (e) {
    showToast(t("Konnte nicht gespeichert werden: ", "Could not be saved: ") + e.message, "error");
  }
}


// == Third Party Plugins ==

// -- Crunchyroll --


// -- Fernsehserien.de --
// ===== Jellyfin NFO Provider =====
let _jellyfinNfoCineinfoConfigured = false;

async function loadJellyfinNfoSettings() {
  try {
    const resp = await fetch('/api/settings/jellyfin-nfo');
    const d = await resp.json();
    _jellyfinNfoCineinfoConfigured = d.cineinfo_configured;
    
    const warnEl = document.getElementById('jellyfinNfoCineinfoWarning');
    if (warnEl) warnEl.style.display = _jellyfinNfoCineinfoConfigured ? 'none' : 'block';

    const chk = (id, val) => { const el = document.getElementById(id); if (el) el.checked = (val === '1'); };
    chk('jellyfinNfoEnabled', d.enabled);
    chk('jellyfinNfoCreateSeries', d.create_series);
    chk('jellyfinNfoCreateSeason', d.create_season);
    chk('jellyfinNfoCreateEpisode', d.create_episode);
    chk('jellyfinNfoCreateMovie', d.create_movie);
    chk('jellyfinNfoMetaPlot', d.meta_plot);
    chk('jellyfinNfoMetaGenres', d.meta_genres);
    chk('jellyfinNfoMetaRating', d.meta_rating);
    chk('jellyfinNfoMetaFsk', d.meta_fsk);
    chk('jellyfinNfoMetaActors', d.meta_actors);
    chk('jellyfinNfoMetaTrailer', d.meta_trailer);
    chk('jellyfinNfoMetaDate', d.meta_date);
    chk('jellyfinNfoMetaStudio', d.meta_studio);
    _applyJellyfinNfoState();
  } catch (e) {
    showToast(t('Jellyfin NFO Einstellungen konnten nicht geladen werden: ', 'Jellyfin NFO settings could not be loaded: ') + e.message);
  }

  // Load global movie subfolder setting
  try {
    const sResp = await fetch('/api/settings');
    const sData = await sResp.json();
    const chkSf = document.getElementById('jellyfinNfoMovieSubfolder');
    if (chkSf) {
      chkSf.checked = sData.movie_subfolder === "1" || sData.filmpalast_movie_subfolder === "1";
    }
  } catch (e) {}
}

function _applyJellyfinNfoState() {
  const mainToggle = document.getElementById('jellyfinNfoEnabled');
  
  if (!_jellyfinNfoCineinfoConfigured && mainToggle) {
    mainToggle.checked = false;
    mainToggle.disabled = true;
  } else if (mainToggle) {
    mainToggle.disabled = false;
  }
  
  const enabled = !!mainToggle?.checked;
  const ids = [
    'jellyfinNfoCreateSeries', 'jellyfinNfoCreateSeason', 'jellyfinNfoCreateEpisode', 'jellyfinNfoCreateMovie',
    'jellyfinNfoMetaPlot', 'jellyfinNfoMetaGenres', 'jellyfinNfoMetaRating', 'jellyfinNfoMetaFsk',
    'jellyfinNfoMetaActors', 'jellyfinNfoMetaTrailer', 'jellyfinNfoMetaDate', 'jellyfinNfoMetaStudio',
    'jellyfinNfoMovieSubfolder'
  ];
  ids.forEach(function(id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
}

async function saveJellyfinNfoSettings() {
  _applyJellyfinNfoState();
  const getChk = (id) => document.getElementById(id)?.checked ? '1' : '0';
  const body = {
    enabled: getChk('jellyfinNfoEnabled'),
    create_series: getChk('jellyfinNfoCreateSeries'),
    create_season: getChk('jellyfinNfoCreateSeason'),
    create_episode: getChk('jellyfinNfoCreateEpisode'),
    create_movie: getChk('jellyfinNfoCreateMovie'),
    meta_plot: getChk('jellyfinNfoMetaPlot'),
    meta_genres: getChk('jellyfinNfoMetaGenres'),
    meta_rating: getChk('jellyfinNfoMetaRating'),
    meta_fsk: getChk('jellyfinNfoMetaFsk'),
    meta_actors: getChk('jellyfinNfoMetaActors'),
    meta_trailer: getChk('jellyfinNfoMetaTrailer'),
    meta_date: getChk('jellyfinNfoMetaDate'),
    meta_studio: getChk('jellyfinNfoMetaStudio')
  };
  try {
    const resp = await fetch('/api/settings/jellyfin-nfo', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const d = await resp.json();
    if (d.ok) showToast(t('Jellyfin NFO Provider gespeichert', 'Jellyfin NFO Provider saved'));
  } catch (e) {
    showToast(t('Fehler: ', 'Error: ') + e.message);
  }
}

async function saveJellyfinNfoMovieSubfolder() {
  const chk = document.getElementById('jellyfinNfoMovieSubfolder');
  if (!chk) return;
  try {
    const resp = await fetch("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filmpalast_movie_subfolder: chk.checked,
        movie_subfolder: chk.checked
      }),
    });
    const data = await resp.json();
    if (data.error) { showToast(data.error); return; }
    showToast(t("Film-Unterordner ", "Movie subfolder ") + (chk.checked ? t("aktiviert","activated") : t("deaktiviert","deactivated")));
  } catch (e) {
    showToast(t("Einstellung konnte nicht gespeichert werden: ", "Setting could not be saved: ") + e.message);
  }
}



// ===== OpenSubtitles =====
//
// Its own GET/PUT pair rather than the aggregated /api/settings payload: the
// API key and the password must never travel back to the browser, so the
// endpoint only reports *whether* one is stored (has_api_key / has_password)
// and the fields stay empty until the user types a new one.

const OS_LANG_FALLBACK = "de,en";

function _osRoot() {
  return document.getElementById("osLanguages");
}

function _osSelectedLanguages() {
  const root = _osRoot();
  if (!root) return [];
  if (window.mfMultiSelect && window.mfMultiSelect.values) {
    return window.mfMultiSelect.values(root);
  }
  return Array.prototype.slice
    .call(root.querySelectorAll('input[type="checkbox"]:checked'))
    .map((box) => box.value);
}

function _applyOpenSubtitlesState() {
  const enabled = !!document.getElementById("osEnabled")?.checked;
  ["osApiKey", "osUsername", "osPassword", "osTestBtn", "osHearingImpaired"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
  const root = _osRoot();
  if (root) {
    root.classList.toggle("is-disabled", !enabled);
    root.querySelectorAll("input,button").forEach((el) => { el.disabled = !enabled; });
  }
}

async function loadOpenSubtitlesSettings() {
  try {
    const resp = await fetch("/api/settings/opensubtitles");
    if (!resp.ok) return;
    const d = await resp.json();

    const chk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = v; };
    chk("osEnabled", d.enabled === "1");

    const user = document.getElementById("osUsername");
    if (user) user.value = d.username || "";

    // Secrets are write-only: an empty field with a "stored" placeholder means
    // "keep what is saved", which is what the PUT handler does with a blank.
    const stored = t("•••••••• (gespeichert)", "•••••••• (saved)");
    const key = document.getElementById("osApiKey");
    if (key) { key.value = ""; key.placeholder = d.has_api_key ? stored : t("API-Key", "API key"); }
    const pw = document.getElementById("osPassword");
    if (pw) { pw.value = ""; pw.placeholder = d.has_password ? stored : t("Passwort", "Password"); }

    const hi = document.getElementById("osHearingImpaired");
    if (hi) hi.value = d.hearing_impaired || "exclude";

    const wanted = String(d.languages || OS_LANG_FALLBACK).split(",").map((c) => c.trim().toLowerCase());
    const root = _osRoot();
    if (root) {
      root.querySelectorAll('input[type="checkbox"]').forEach(function (box) {
        box.checked = wanted.indexOf(String(box.value).toLowerCase()) !== -1;
      });
      if (window.mfMultiSelect && window.mfMultiSelect.refresh) window.mfMultiSelect.refresh(root);
      // Saved on close, not on every tick — one PUT per visit instead of one
      // per language the user clicks through.
      if (!root.dataset.osBound) {
        root.dataset.osBound = "1";
        root.addEventListener("mf-multiselect-close", saveOpenSubtitlesOptions);
      }
    }
    _applyOpenSubtitlesState();
  } catch (e) {
    showToast(t("OpenSubtitles-Einstellungen konnten nicht geladen werden: ", "OpenSubtitles settings could not be loaded: ") + e.message);
  }
}

async function _putOpenSubtitles(body) {
  const resp = await fetch("/api/settings/opensubtitles", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return resp.json();
}

// Toggles, languages and the SDH filter — persisted immediately on change.
async function saveOpenSubtitlesOptions() {
  _applyOpenSubtitlesState();
  try {
    await _putOpenSubtitles({
      enabled: document.getElementById("osEnabled")?.checked ? "1" : "0",
      languages: _osSelectedLanguages(),
      hearing_impaired: document.getElementById("osHearingImpaired")?.value || "exclude",
    });
  } catch (e) { /* silent — same as the other option toggles */ }
}

async function saveOpenSubtitlesSettings() {
  const keyEl = document.getElementById("osApiKey");
  const pwEl = document.getElementById("osPassword");
  const apiKey = (keyEl?.value || "").trim();
  const password = (pwEl?.value || "").trim();
  const body = { username: (document.getElementById("osUsername")?.value || "").trim() };
  if (apiKey) body.api_key = apiKey;        // only send when actually typed
  if (password) body.password = password;
  try {
    const data = await _putOpenSubtitles(body);
    if (data.ok) {
      showToast(t("OpenSubtitles gespeichert", "OpenSubtitles saved"));
      const stored = t("•••••••• (gespeichert)", "•••••••• (saved)");
      if (keyEl && apiKey) { keyEl.value = ""; keyEl.placeholder = stored; }
      if (pwEl && password) { pwEl.value = ""; pwEl.placeholder = stored; }
    } else {
      showToast(data.error || t("Fehler", "Error"));
    }
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}

async function testOpenSubtitles(btn) {
  const result = document.getElementById("osTestResult");
  if (btn) { btn.disabled = true; btn.textContent = t("Teste…", "Testing…"); }
  const body = { username: (document.getElementById("osUsername")?.value || "").trim() };
  const apiKey = (document.getElementById("osApiKey")?.value || "").trim();
  const password = (document.getElementById("osPassword")?.value || "").trim();
  if (apiKey) body.api_key = apiKey;
  if (password) body.password = password;
  try {
    const resp = await fetch("/api/settings/opensubtitles/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await resp.json();
    if (result) {
      result.style.display = "block";
      if (d.ok) {
        let msg = t("✓ Angemeldet", "✓ Logged in");
        if (d.allowed_downloads != null) {
          msg += " · " + t("Downloads pro Tag: ", "Downloads per day: ") + d.allowed_downloads;
        }
        if (d.vip) msg += " · VIP";
        result.textContent = msg;
        result.style.color = "var(--success, #2ecc71)";
        showToast(msg, "success");
      } else {
        const map = {
          no_api_key: t("✗ Kein API-Key hinterlegt", "✗ No API key configured"),
          bad_api_key: t("✗ API-Key ungültig", "✗ API key invalid"),
          no_credentials: t("✗ Bitte Benutzername und Passwort angeben", "✗ Please enter username and password"),
          bad_credentials: t("✗ Login fehlgeschlagen — Zugangsdaten prüfen", "✗ Login failed — check credentials"),
          rate_limited: t("✗ Zu viele Anfragen — später erneut versuchen", "✗ Rate limited — try again later"),
          unreachable: t("✗ OpenSubtitles nicht erreichbar", "✗ OpenSubtitles unreachable"),
          requests_missing: t("✗ Abhängigkeit 'requests' fehlt", "✗ Dependency 'requests' is missing"),
        };
        const errMsg = map[d.error] || t("✗ Verbindung fehlgeschlagen", "✗ Connection failed");
        result.textContent = errMsg;
        result.style.color = "var(--danger, #e74c3c)";
        showToast(errMsg, "error");
      }
    }
  } catch (e) {
    if (result) {
      result.style.display = "block";
      result.textContent = t("✗ Fehler: ", "✗ Error: ") + e.message;
      result.style.color = "var(--danger, #e74c3c)";
    }
  } finally {
    if (btn) {
      setTimeout(() => {
        btn.textContent = t("Verbindung testen", "Test connection");
        _applyOpenSubtitlesState();
      }, 300);
    }
  }
}
// ===== ComicVine (comic library enrichment) =====
//
// Its own GET/PUT pair rather than the aggregated /api/settings payload, for
// the same reason OpenSubtitles has one: the API key must never travel back to
// the browser. The GET reports only has_api_key, the field stays empty, and a
// save without typing anything keeps the stored key.
//
// The GET also returns the throttle status. ComicVine allows 200 requests per
// resource and hour and bans the key on violation, so MediaForge caps itself
// below that — and when enrichment goes quiet mid-scan, "budget spent, resumes
// next hour" is the answer the user needs, not a silent nothing.

function _applyComicvineState() {
  const enabled = !!document.getElementById("cvEnabled")?.checked;
  ["cvApiKey", "cvSaveBtn", "cvTestBtn"].forEach(function (id) {
    const el = document.getElementById(id);
    if (el) el.disabled = !enabled;
  });
}

function _renderComicvineThrottle(th) {
  const el = document.getElementById("cvThrottle");
  if (!el) return;
  if (!th) { el.style.display = "none"; return; }
  el.style.display = "block";
  if (th.cooldown_seconds > 0) {
    const mins = Math.ceil(th.cooldown_seconds / 60);
    el.textContent = t(
      "ComicVine hat das Limit gemeldet — pausiert für noch " + mins + " Min.",
      "ComicVine reported the rate limit — paused for another " + mins + " min."
    );
    el.style.color = "var(--warning, #f39c12)";
    return;
  }
  const left = Math.min(th.remaining_volumes, th.remaining_issues);
  el.textContent = t(
    "Abfragen in dieser Stunde übrig: " + left + " von " + th.limit,
    "Requests left this hour: " + left + " of " + th.limit
  );
  el.style.color = "var(--text-secondary, #999)";
}

async function loadComicvineSettings() {
  try {
    const resp = await fetch("/api/settings/comicvine");
    if (!resp.ok) return;
    const d = await resp.json();

    const chk = document.getElementById("cvEnabled");
    if (chk) chk.checked = d.enabled === "1";

    // Write-only secret: an empty field with a "stored" placeholder means
    // "keep what is saved", which is what the PUT handler does with a blank.
    const key = document.getElementById("cvApiKey");
    if (key) {
      key.value = "";
      key.placeholder = d.has_api_key
        ? t("•••••••• (gespeichert)", "•••••••• (saved)")
        : t("API-Key", "API key");
    }
    _renderComicvineThrottle(d.throttle);
    _applyComicvineState();
  } catch (e) {
    showToast(t("ComicVine-Einstellungen konnten nicht geladen werden: ", "ComicVine settings could not be loaded: ") + e.message);
  }
}

async function _putComicvine(body) {
  const resp = await fetch("/api/settings/comicvine", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return resp.json();
}

// The master toggle — persisted immediately on change.
async function saveComicvineOptions() {
  _applyComicvineState();
  try {
    await _putComicvine({ enabled: document.getElementById("cvEnabled")?.checked ? "1" : "0" });
  } catch (e) { /* silent — same as the other option toggles */ }
}

async function saveComicvineSettings() {
  const keyEl = document.getElementById("cvApiKey");
  const apiKey = (keyEl?.value || "").trim();
  const body = {};
  if (apiKey) body.api_key = apiKey;   // only sent when actually typed
  try {
    const data = await _putComicvine(body);
    if (data.ok) {
      showToast(t("ComicVine gespeichert", "ComicVine saved"));
      if (keyEl && apiKey) {
        keyEl.value = "";
        keyEl.placeholder = t("•••••••• (gespeichert)", "•••••••• (saved)");
      }
    } else {
      showToast(data.error || t("Fehler", "Error"));
    }
  } catch (e) {
    showToast(t("Fehler: ", "Error: ") + e.message);
  }
}

async function testComicvine(btn) {
  const result = document.getElementById("cvTestResult");
  if (btn) { btn.disabled = true; btn.textContent = t("Teste…", "Testing…"); }
  const body = {};
  const apiKey = (document.getElementById("cvApiKey")?.value || "").trim();
  if (apiKey) body.api_key = apiKey;
  try {
    const resp = await fetch("/api/settings/comicvine/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const d = await resp.json();
    if (result) {
      result.style.display = "block";
      if (d.ok) {
        const msg = t("✓ Verbunden", "✓ Connected") + " · " +
          t("Abfragen übrig: ", "Requests left: ") + d.remaining + "/" + d.limit;
        result.textContent = msg;
        result.style.color = "var(--success, #2ecc71)";
        showToast(msg, "success");
      } else {
        const map = {
          no_api_key: t("✗ Kein API-Key hinterlegt", "✗ No API key configured"),
          invalid_key: t("✗ API-Key ungültig", "✗ API key invalid"),
          not_found: t("✗ Keine Ergebnisse — API-Key prüfen", "✗ No results — check the API key"),
          rate_limited: t("✗ Limit erreicht — ComicVine pausiert für eine Stunde", "✗ Rate limited — ComicVine paused for an hour"),
          cooldown: t("✗ Pausiert nach Limit-Überschreitung — später erneut versuchen", "✗ Paused after a rate-limit hit — try again later"),
          throttled: t("✗ Stundenkontingent aufgebraucht — später erneut versuchen", "✗ Hourly budget spent — try again later"),
          unreachable: t("✗ ComicVine nicht erreichbar", "✗ ComicVine unreachable"),
          bad_response: t("✗ Unerwartete Antwort von ComicVine", "✗ Unexpected response from ComicVine"),
        };
        const errMsg = map[d.error] || t("✗ Verbindung fehlgeschlagen", "✗ Connection failed");
        result.textContent = errMsg;
        result.style.color = "var(--danger, #e74c3c)";
        showToast(errMsg, "error");
      }
    }
  } catch (e) {
    if (result) {
      result.style.display = "block";
      result.textContent = t("✗ Fehler: ", "✗ Error: ") + e.message;
      result.style.color = "var(--danger, #e74c3c)";
    }
  } finally {
    if (btn) {
      setTimeout(() => {
        btn.textContent = t("Verbindung testen", "Test connection");
        _applyComicvineState();
      }, 300);
    }
    // The test spends one request — refresh the counter shown under it.
    try {
      const r = await fetch("/api/settings/comicvine");
      if (r.ok) _renderComicvineThrottle((await r.json()).throttle);
    } catch (e) { /* the counter is informational */ }
  }
}
