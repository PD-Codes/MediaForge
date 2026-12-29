// ============================================================
// Library — which folder holds what
// ============================================================
// The dialog of templates/_library_folders.html. It starts with every location
// and the folders that were given to another library, and steps into a location
// to choose for more of them. Nothing is stored before "Save"; the server
// (routes/library_folders.py) then reads the changed locations again.

(function () {
  "use strict";

  var overlay = document.getElementById("libFolders");
  if (!overlay) return;                 // not an admin

  var dialog = overlay.firstElementChild;
  var LABELS = window.LIBRARY_FOLDER_KINDS;
  var PER_PAGE = 20;                    // the server's page size for a listing

  var _locations = [];                  // {key, name, path, kinds, folders, missing}, edited in place
  var _stored = {};                     // key -> what the server has, as text
  var _at = null;                       // {loc, folder} while inside a location
  var _listing = null;                  // the server's page of the folders in there
  var _page = 0;
  var _rows = [];                       // what is on screen, see rowsNow()
  var _anchor = null;                   // the row a Shift-click counts from
  var _kind = "";                       // the shelf the dialog was opened from
  var _seq = 0;
  var _opener = null;

  function $id(id) { return document.getElementById(id); }
  // Not every page with this dialog has a say(), see library_move.js.
  function say(text) { _libMoveToast(text); }
  function esc(value) { return window.mfEscape(value); }
  function has(folders, folder) { return Object.prototype.hasOwnProperty.call(folders, folder); }
  function textOf(loc) {
    var folders = Object.keys(loc.folders).sort().map(function (f) { return [f, loc.folders[f].slice().sort()]; });
    return JSON.stringify([loc.kinds.slice().sort(), folders]);
  }
  function changed() { return _locations.filter(function (loc) { return textOf(loc) !== _stored[loc.key]; }); }
  function nameOf(loc) { return loc.key === "default" ? t("Download-Ordner", "Download folder") : loc.name; }

  /** What a folder counts as: {kinds, own}, own when it was chosen for itself. */
  function given(loc, folder) {
    for (var at = folder; at; at = at.slice(0, Math.max(0, at.lastIndexOf("/")))) {
      if (has(loc.folders, at)) return { kinds: loc.folders[at], own: at === folder };
    }
    return { kinds: loc.kinds, own: !folder };
  }

  function set(loc, folder, kinds) {
    if (folder) loc.folders[folder] = kinds;
    else loc.kinds = kinds;
  }

  /** A click on a kind: the first one says what the folder is, more add to it,
   *  and with the last one gone it goes along with the folder above again. */
  function choose(loc, folder, kind) {
    var now = given(loc, folder), kinds = [];
    if (kind !== "none") {
      kinds = !now.own ? [kind]
        : now.kinds.indexOf(kind) === -1 ? now.kinds.concat(kind)
        : now.kinds.filter(function (k) { return k !== kind; });
    }
    if (folder && now.own && !kinds.length && (kind !== "none" || !now.kinds.length)) delete loc.folders[folder];
    else set(loc, folder, kinds);
  }

  // ---- what is on screen ----

  function rowsNow() {
    if (_at) {
      var rows = [{ loc: _at.loc, folder: _at.folder, all: true }];
      ((_listing || {}).folders || []).forEach(function (entry) {
        rows.push({
          loc: _at.loc, folder: (_at.folder ? _at.folder + "/" : "") + entry.name,
          name: entry.name, found: entry.found, suggest: entry.suggest, location: entry.location
        });
      });
      return rows;
    }
    var all = [];
    _locations.forEach(function (loc) {
      all.push({ loc: loc, folder: "" });
      Object.keys(loc.folders).sort().forEach(function (folder) { all.push({ loc: loc, folder: folder, inside: true }); });
    });
    _page = Math.min(_page, Math.max(0, Math.ceil(all.length / PER_PAGE) - 1));
    _listing = { total: all.length, page: _page };
    return all.slice(_page * PER_PAGE, (_page + 1) * PER_PAGE);
  }

  function foundText(found) {
    var more = found.more ? "+" : "";
    var parts = [[found.video, "Videos", "videos"], [found.comic, "CBZ/CBR", "CBZ/CBR"],
                 [found.book, "eBooks", "eBooks"], [found.pdf, "PDF", "PDF"]]
      .filter(function (p) { return p[0]; })
      .map(function (p) { return p[0] + more + " " + t(p[1], p[2]); });
    return parts.join(", ") || (found.more ? "" : t("Keine Medien", "No media"));
  }

  function chips(row) {
    var now = given(row.loc, row.folder);
    return '<div class="lf-chips" role="group" aria-label="' + esc(t("Inhalt", "Contents")) + '">' +
      Object.keys(LABELS).map(function (kind) {
        var on = kind === "none" ? !now.kinds.length : now.kinds.indexOf(kind) !== -1;
        return '<button type="button" class="lf-chip' + (kind === "none" ? " lf-chip--none" : "") +
          (on ? (now.own ? " is-on" : " is-inherited") : "") + '" data-kind="' + kind + '" aria-pressed="' + on + '"' +
          (on && !now.own ? ' title="' + esc(t("Übernommen vom Ordner darüber", "Taken from the folder above")) + '"' : "") +
          ">" + esc(LABELS[kind]) + "</button>";
      }).join("") + "</div>";
  }

  function iconButton(action, label, path) {
    return '<button type="button" class="lf-icon" data-act="' + action + '" title="' + esc(label) + '" aria-label="' +
      esc(label) + '"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + path + "</svg></button>";
  }

  function rowHtml(row, index) {
    var loc = row.loc, own = row.folder && given(loc, row.folder).own;
    var title = row.all ? t("Alles in diesem Ordner", "Everything in this folder")
      : row.name || row.folder.split("/").join(" › ") || nameOf(loc);
    var sub = "";
    if (row.location) sub = esc(t("Eigener Speicherort", "A location of its own"));
    else if (row.inside) sub = (loc.missing || []).indexOf(row.folder) === -1 ? "" : esc(t("Ordner nicht gefunden", "Folder not found"));
    else if (row.found) sub = esc(foundText(row.found));
    else if (!row.all) sub = '<span class="lf-path">' + esc(loc.path) + "</span>";
    else if (["manga", "comic"].every(function (kind) { return given(loc, row.folder).kinds.indexOf(kind) !== -1; })) {
      sub = esc(t("Manga und Comics werden nach den Angaben in den Dateien getrennt",
                  "Manga and comics are told apart by what their files say"));
    }
    if (row.suggest && !own) {
      sub += (sub ? " · " : "") + '<button type="button" class="lf-link" data-act="suggest">' +
        esc(t("Vorschlag: ", "Suggestion: ") + LABELS[row.suggest]) + "</button>";
    }
    var tools = own
      ? iconButton("reset", t("Wieder wie der Ordner darüber", "Like the folder above again"),
                   '<path d="M3 12a9 9 0 109-9 9 9 0 00-6.4 2.6L3 8"/><path d="M3 3v5h5"/>')
      : !row.folder && !row.all && loc.key !== "default"
        ? iconButton("remove", t("Speicherort entfernen", "Remove location"),
                     '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/>')
        : "";
    var name = row.all ? '<span class="lf-name">' + esc(title) + "</span>"
      : '<button type="button" class="lf-name" data-act="open"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
        'stroke-width="2" stroke-linejoin="round" aria-hidden="true"><path d="M3 6a2 2 0 012-2h4l2 3h8a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2z"/></svg>' +
        "<span>" + esc(title) + "</span></button>";
    return '<div class="lf-row' + (row.inside ? " lf-row--inside" : "") + (row.all ? " lf-row--all" : "") +
      '" data-row="' + index + '"><div class="lf-what">' + name + (sub ? '<div class="lf-sub">' + sub + "</div>" : "") +
      "</div>" + (row.location ? "" : chips(row)) + '<div class="lf-row-tools">' + tools + "</div></div>";
  }

  function render() {
    // The list is drawn anew; the button that was just used keeps the focus.
    var active = document.activeElement, box = active && active.closest && active.closest(".lf-row");
    var focus = box && ('.lf-row[data-row="' + box.dataset.row + '"] ' +
      (active.dataset.kind ? '[data-kind="' + active.dataset.kind + '"]' : ".lf-name"));
    _rows = rowsNow();
    $id("lfRows").innerHTML = _rows.map(rowHtml).join("") +
      (_at && _listing && !_listing.total ? '<p class="lf-empty">' + esc(_listing.error ||
        ($id("lfSearch").value ? t("Kein Ordner gefunden.", "No folder found.")
                               : t("Hier sind keine Unterordner.", "There are no folders in here."))) + "</p>" : "") +
      (!_locations.length || (_at && !_listing) ? '<p class="lf-empty">' + esc(t("Wird geladen…", "Loading…")) + "</p>" : "");
    if (focus) {
      var target = $id("lfRows").querySelector(focus);
      if (target) target.focus({ preventScroll: true });
    }

    var steps = _at ? _at.folder.split("/").filter(Boolean) : [];
    var crumbs = [t("Alle Speicherorte", "All locations")].concat(_at ? [nameOf(_at.loc)] : [], steps);
    $id("lfCrumbs").innerHTML = crumbs.map(function (label, i) {
      return i === crumbs.length - 1 ? '<span aria-current="page">' + esc(label) + "</span>"
        : '<button type="button" class="lf-link" data-crumb="' + i + '">' + esc(label) + "</button><span aria-hidden=\"true\">›</span>";
    }).join("");
    $id("lfSearch").hidden = !_at;
    $id("lfAdd").hidden = !!_at;

    var offers = _rows.filter(function (row) { return row.suggest && !given(row.loc, row.folder).own; }).length;
    $id("lfSuggest").hidden = !offers;
    $id("lfSuggest").textContent = offers === 1 ? t("1 Vorschlag übernehmen", "Accept 1 suggestion")
      : t(offers + " Vorschläge übernehmen", "Accept " + offers + " suggestions");

    var total = (_listing || {}).total || 0, from = ((_listing || {}).page || 0) * PER_PAGE;
    var back = overlay.querySelector('[data-page="-1"]'), next = overlay.querySelector('[data-page="1"]');
    back.hidden = next.hidden = $id("lfPageText").hidden = total <= PER_PAGE;
    back.disabled = !from;
    next.disabled = from + PER_PAGE >= total;
    $id("lfPageText").textContent = (from + 1) + "–" + Math.min(total, from + PER_PAGE) + " " + t("von", "of") + " " + total;
    $id("lfRangeHint").hidden = !(_at && total > 3 && window.matchMedia("(hover: hover)").matches);
    $id("lfPager").hidden = next.hidden && $id("lfRangeHint").hidden;

    var count = changed().length;
    $id("lfSave").disabled = !count;
    $id("lfState").textContent = count ? t("Noch nicht gespeichert", "Not saved yet") : "";
  }

  // ---- moving around ----

  async function list() {
    if (!_at) { render(); return; }
    var seq = ++_seq;
    var query = new URLSearchParams({
      location: _at.loc.key, folder: _at.folder, page: _page, q: $id("lfSearch").value.trim(),
      kinds: given(_at.loc, _at.folder).kinds.join(",") || "none"
    });
    var answer;
    try {
      var resp = await fetch("/api/library/folders/browse?" + query);
      answer = await resp.json();
      if (!resp.ok) throw new Error(answer.error);
    } catch (e) {
      answer = { total: 0, error: t("Der Ordner ist nicht erreichbar.", "The folder cannot be reached.") };
    }
    if (seq !== _seq) return;
    _listing = answer;
    _page = answer.page || 0;
    $id("lfRows").style.minHeight = "";
    render();
  }

  function go(loc, folder) {
    _at = loc ? { loc: loc, folder: folder } : null;
    _page = 0;
    _anchor = null;
    _listing = null;
    $id("lfSearch").value = "";
    $id("lfRows").scrollTop = dialog.scrollTop = 0;
    // Keeps its height until the folders are there.
    $id("lfRows").style.minHeight = loc ? $id("lfRows").offsetHeight + "px" : "";
    dialog.focus({ preventScroll: true });
    render();
    if (loc) list();
  }

  async function load() {
    var resp = await fetch("/api/library/folders");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    take((await resp.json()).locations);
  }

  /** The server's list, with what was changed here but not saved yet. The
   *  objects stay the same: what is on screen goes on writing to them. */
  function take(locations) {
    var before = _locations, drafts = changed();
    _stored = {};
    _locations = locations.map(function (loc) {
      var known = before.find(function (old) { return old.key === loc.key; });
      _stored[loc.key] = textOf(loc);
      if (!known) return loc;
      return drafts.indexOf(known) === -1 ? Object.assign(known, loc) : known;
    });
    if (_at && _locations.indexOf(_at.loc) === -1) _at = null;
  }

  async function open(kind, opener) {
    _kind = kind || "";
    _opener = opener || null;
    _locations = [];
    _stored = {};
    dialog.inert = false;
    overlay.style.display = "block";
    if (window.MFScrollLock) window.MFScrollLock.lock();
    go(null);
    try {
      await load();
      render();
    } catch (e) {
      close();
      say(t("Ordner konnten nicht geladen werden: ", "Could not load the folders: ") + e.message);
    }
  }

  function close() {
    overlay.style.display = "none";
    if (window.MFScrollLock) window.MFScrollLock.unlock();
    if (_opener) _opener.focus({ preventScroll: true });
  }

  async function cancel() {
    if (dialog.inert) return;           // being saved
    if (changed().length && !await showConfirm(
      esc(t("Deine Änderungen an den Ordnern gehen verloren.", "Your changes to the folders will be lost.")),
      t("Verwerfen", "Discard"), t("Nicht speichern?", "Discard changes?"))) return;
    close();
  }

  // ---- server ----

  async function send(url, method, body) {
    var resp = await fetch(url, {
      method: method, headers: { "Content-Type": "application/json" }, body: body && JSON.stringify(body)
    });
    var data = await resp.json().catch(function () { return {}; });
    if (!resp.ok || data.error) throw new Error(data.error || "HTTP " + resp.status);
    return data;
  }

  /** The page behind the dialog shows what is being read again. */
  function refreshPage() {
    if (typeof window.libFetch === "function") window.libFetch();
    else if (typeof window.libHubLoad === "function") window.libHubLoad();
    if (typeof window.loadCustomPaths === "function") window.loadCustomPaths();
    document.querySelectorAll("#defaultPathKinds [data-media-kind]").forEach(function (box) {
      box.checked = _locations[0].kinds.indexOf(box.dataset.mediaKind) !== -1;
    });
  }

  async function save() {
    var locations = {};
    changed().forEach(function (loc) { locations[loc.key] = { kinds: loc.kinds, folders: loc.folders }; });
    dialog.inert = true;                // a choice made from here on would be lost
    $id("lfState").textContent = t("Wird gespeichert…", "Saving…");
    try {
      var data = await send("/api/library/folders", "PUT", { locations: locations });
      close();
      say(data.created.length
        ? t("Gespeichert. Eigener Speicherort: ", "Saved. A location of its own now: ") + data.created.join(", ")
        : t("Gespeichert, die Ordner werden neu eingelesen", "Saved, the folders are being read again"));
      refreshPage();
    } catch (e) {
      dialog.inert = false;
      render();
      dialog.focus({ preventScroll: true });
      say(t("Konnte nicht gespeichert werden: ", "Could not be saved: ") + e.message);
    }
  }

  async function add(ev) {
    ev.preventDefault();
    // The Windows Explorer copies a path in quotes.
    var path = $id("lfAddPath").value.trim().replace(/^"(.*)"$/, "$1");
    if (!path) return;
    var name = path.replace(/[\\/]+$/, "").split(/[\\/]/).pop();
    if (!name || _locations.some(function (loc) { return loc.name === name; })) name = path;
    try {
      await send("/api/custom-paths", "POST", {
        name: name, path: path, media_kinds: [_kind || "none"], existing: true
      });
      $id("lfAddPath").value = "";
      say(t("Speicherort hinzugefügt", "Location added"));
      await load();
      _page = Infinity;                 // the new one is the last
      render();
      refreshPage();
    } catch (e) {
      say({
        "folder not found": t("Diesen Ordner gibt es auf dem Server nicht", "There is no such folder on the server"),
        "already a location": t("Dieser Ordner ist schon ein Speicherort", "This folder is a location already")
      }[e.message] || e.message);
    }
  }

  async function removeLocation(loc) {
    if (!await showConfirm(
      esc(t("„" + loc.name + "“ ist danach kein Speicherort mehr. Die Dateien bleiben liegen.",
            "“" + loc.name + "” is no location any more after this. Its files stay where they are.")),
      t("Entfernen", "Remove"), t("Speicherort entfernen?", "Remove location?"))) return;
    try {
      await send("/api/custom-paths/" + loc.key, "DELETE");
      await load();
      render();
      refreshPage();
    } catch (e) {
      say(e.message);
    }
  }

  // ---- events ----

  function onRowClick(ev) {
    var button = ev.target.closest("button"), box = ev.target.closest(".lf-row");
    if (!button || !box) return;
    var index = Number(box.dataset.row), row = _rows[index];
    var act = button.dataset.act;
    if (button.dataset.kind) {
      if (ev.shiftKey && _at && _anchor) {
        var kinds = given(_rows[_anchor].loc, _rows[_anchor].folder).kinds;
        for (var i = Math.min(index, _anchor); i <= Math.max(index, _anchor); i++) {
          if (!_rows[i].all && !_rows[i].location) set(_rows[i].loc, _rows[i].folder, kinds.slice());
        }
      } else {
        choose(row.loc, row.folder, button.dataset.kind);
        _anchor = row.all ? null : index;
      }
      render();
      if (_at && row.all) list();       // other suggestions
    } else if (act === "open") {
      var target = row.location && _locations.find(function (loc) { return loc.key === row.location; });
      go(target || row.loc, target ? "" : row.folder);
    } else if (act === "suggest") {
      set(row.loc, row.folder, [row.suggest]);
      render();
    } else if (act === "reset") {
      delete row.loc.folders[row.folder];
      render();
    } else if (act === "remove") {
      removeLocation(row.loc);
    }
  }

  $id("lfRows").addEventListener("click", onRowClick);
  $id("lfRows").addEventListener("mousedown", function (ev) { if (ev.shiftKey) ev.preventDefault(); });
  $id("lfCrumbs").addEventListener("click", function (ev) {
    var step = ev.target.closest("[data-crumb]");
    if (!step) return;
    var depth = Number(step.dataset.crumb);
    go(depth ? _at.loc : null, depth ? _at.folder.split("/").slice(0, depth - 1).join("/") : "");
  });
  $id("lfPager").addEventListener("click", function (ev) {
    var step = ev.target.closest("[data-page]");
    if (!step) return;
    _page += Number(step.dataset.page);
    _anchor = null;
    $id("lfRows").scrollTop = 0;
    list();
  });
  $id("lfSuggest").addEventListener("click", function () {
    _rows.forEach(function (row) {
      if (row.suggest && !given(row.loc, row.folder).own) set(row.loc, row.folder, [row.suggest]);
    });
    render();
  });
  var _typing = null;
  $id("lfSearch").addEventListener("input", function () {
    clearTimeout(_typing);
    _typing = setTimeout(function () { _page = 0; _anchor = null; list(); }, 250);
  });
  $id("lfAdd").addEventListener("submit", add);
  $id("lfSave").addEventListener("click", save);
  $id("lfCancel").addEventListener("click", cancel);
  $id("lfClose").addEventListener("click", cancel);
  overlay.addEventListener("click", function (ev) { if (ev.target === overlay) cancel(); });
  document.addEventListener("keydown", function (ev) {
    if (overlay.style.display === "none" || $id("confirmModal").style.display !== "none") return;
    if (ev.key === "Escape") { ev.preventDefault(); cancel(); return; }
    if (ev.key !== "Tab") return;
    var stops = Array.prototype.filter.call(overlay.querySelectorAll("button:not([disabled]), input"),
      function (el) { return el.offsetParent; });
    var first = stops[0], last = stops[stops.length - 1], at = document.activeElement;
    if (!overlay.contains(at) || (ev.shiftKey ? at === first || at === dialog : at === last)) {
      ev.preventDefault();
      (ev.shiftKey ? last : first).focus();
    }
  });
  document.addEventListener("click", function (ev) {
    var button = ev.target.closest && ev.target.closest("[data-library-folders]");
    if (button) open(button.dataset.libraryFolders, button);
  });
})();
