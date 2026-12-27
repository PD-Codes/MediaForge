// ============================================================
// MediaForge — eBook reader: highlights, notes and the popup on the page
// ============================================================
// One popup (#readerPop) serves three moments: text was just selected, a
// highlight was clicked, a footnote was asked for. Highlights belong to the
// account and live on the server; what somebody typed only leaves the form
// once the server has it.

(function () {
  "use strict";

  var MAX_TEXT = 5000;          // same limits as routes/reading.py
  var COLORS = ["yellow", "green", "blue", "pink"];

  var _host = null;             // see setup()
  var _bookKey = "";
  var _items = [];              // {id, location, text, note, color, chapter, percent}
  var _drawn = [];              // {item, rects} of what is on screen, rects in the frame's coordinates
  var _pop = null;              // what the popup is about: {item} | {selection} | {jump}
  var _rect = null;             // where on screen that is
  var _color = "yellow";
  var _loadSeq = 0;

  function $id(id) { return document.getElementById(id); }
  function tr(de, en) { return (typeof t === "function") ? t(de, en) : en; }

  /**
   * host: rendition() the live epub.js rendition or null, title(), toast(text),
   *       copy(text), go(cfi) -> Promise once it is on screen,
   *       describe(contents, range) -> {chapter, percent}
   */
  function setup(host) {
    _host = host;
    COLORS.forEach(function (color) {
      $id("readerPop").querySelector('[data-hue="' + color + '"]')
        .addEventListener("click", function () { pickColor(color); });
    });
    var clicks = {
      readerMarkNote: editNote, readerMarkCopy: copyCurrent, readerMarkDelete: removeCurrent,
      readerNoteSave: submit, readerNoteCancel: hide, readerNotesCopy: copyAll,
      readerPopJump: function () { var jump = _pop.jump; hide(); jump(); }
    };
    Object.keys(clicks).forEach(function (id) {
      $id(id).addEventListener("click", function (ev) { ev.stopPropagation(); clicks[id](); });
    });
    $id("readerNoteText").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); submit(); }
    });
  }

  // ---- server ----

  function post(path, body, keepalive) {
    return fetch("/api/reading/" + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      keepalive: !!keepalive
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (r.ok && data.ok) return data;
        throw new Error(data.error || "http");
      });
    });
  }

  function load(bookKey) {
    _bookKey = bookKey;
    var seq = ++_loadSeq;
    fetch("/api/reading/highlights?book=" + encodeURIComponent(bookKey))
      .then(function (r) { if (!r.ok) throw new Error("http"); return r.json(); })
      .then(function (data) {
        if (seq !== _loadSeq) return;
        _items = data.highlights || [];
        refresh();
      })
      .catch(function () {
        if (seq !== _loadSeq) return;
        _host.toast(tr("Deine Markierungen konnten nicht geladen werden.",
                       "Your highlights could not be loaded."));
      });
  }

  function saveError(err) {
    return err && err.message === "too_many"
      ? tr("In diesem Buch sind schon 500 Stellen markiert. Mehr geht nicht.",
           "This book already has 500 highlights, which is the limit.")
      : tr("Nicht gespeichert. Prüfe die Verbindung und versuche es noch einmal.",
           "Not saved. Check the connection and try again.");
  }

  // ---- on the page ----

  // Compared without white space: a selection and a range break lines in
  // different places.
  function plain(s) { return String(s).replace(/[\s\u00AD]+/g, ""); }

  function draw() {
    _drawn = [];
    var rendition = _host.rendition();
    if (!rendition || !window.ePub) return;
    rendition.views().forEach(function (view) {
      if (!view.contents || !view.element) return;
      Array.prototype.forEach.call(view.element.querySelectorAll(".mfr-marks--hl"),
        function (el) { el.remove(); });
      _items.forEach(function (item) {
        try {
          if (new window.ePub.CFI(item.location).spinePos !== view.index) return;
          var range = view.contents.range(item.location);
          // The same book in another format: the place exists there too, but
          // it holds other words.
          if (!range || plain(range.toString()).indexOf(plain(item.text)) !== 0) return;
          var mark = window.MFReaderText.paint(view.element, range,
            "mfr-marks--hl mfr-hue--" + (COLORS.indexOf(item.color) < 0 ? COLORS[0] : item.color), 0, 0);
          mark.el.classList.toggle("has-note", !!item.note);
          _drawn.push({ item: item, rects: mark.rects, view: view });
        } catch (e) { /* a place this file does not have */ }
      });
    });
  }

  /** The highlight under a point of the book's frame. */
  function at(x, y) {
    for (var i = _drawn.length - 1; i >= 0; i--) {
      var hit = _drawn[i].rects.some(function (r) {
        return x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
      });
      if (hit) return _drawn[i].item;
    }
    return null;
  }

  /** The part of some boxes in the book's frame that can be seen, in window coordinates. */
  function onScreen(view, rects) {
    var frame = view.element.getBoundingClientRect();
    var stage = $id("readerEpub").getBoundingClientRect();
    var out = null;
    rects.forEach(function (r) {
      var box = { left: r.left + frame.left, right: r.right + frame.left,
                  top: r.top + frame.top, bottom: r.bottom + frame.top };
      if (box.right < stage.left || box.left > stage.right ||
          box.bottom < stage.top || box.top > stage.bottom) return;
      out = out ? { left: Math.min(out.left, box.left), right: Math.max(out.right, box.right),
                    top: Math.min(out.top, box.top), bottom: Math.max(out.bottom, box.bottom) } : box;
    });
    return out;
  }

  // ---- popup ----

  function show(pop, rect) {
    var item = pop.item;
    _pop = pop;
    _rect = rect;
    $id("readerPop").hidden = false;
    $id("readerMarkBar").hidden = !item && !pop.selection;
    $id("readerMarkDelete").hidden = !item;
    $id("readerMarkDelete").classList.remove("is-armed");
    $id("readerMarkDelete").textContent = tr("Löschen", "Delete");
    $id("readerPopJump").hidden = !pop.jump;
    $id("readerNoteForm").hidden = true;
    text(pop.text || (item && item.note) || "");
    showColor(item ? item.color : "");
    place();
    if (!pop.selection) $id("readerPop").focus({ preventScroll: true });
  }

  function text(value) {
    $id("readerPopText").textContent = value;
    $id("readerPopText").hidden = !value;
  }

  function showColor(color) {
    COLORS.forEach(function (c) {
      $id("readerPop").querySelector('[data-hue="' + c + '"]')
        .setAttribute("aria-pressed", c === color ? "true" : "false");
    });
  }

  function place() {
    var el = $id("readerPop");
    var shell = $id("readerShell").getBoundingClientRect();
    var stage = $id("readerEpub").getBoundingClientRect();
    var h = el.offsetHeight, w = el.offsetWidth;
    var top;
    if (window.matchMedia("(pointer: coarse)").matches) {
      // Out of the way of the selection handles and the system's own menu; at
      // the top while typing, where the keyboard cannot cover it.
      var low = _rect && _rect.bottom > stage.bottom - h - 40;
      top = low || !$id("readerNoteForm").hidden ? stage.top : stage.bottom - h;
    } else if (!_rect) {
      top = stage.bottom - h;
    } else {
      top = _rect.top - h - 8;
      if (top < stage.top) top = Math.min(_rect.bottom + 8, stage.bottom - h);
    }
    var middle = _rect ? (_rect.left + _rect.right) / 2 : (stage.left + stage.right) / 2;
    el.style.top = Math.round(top - shell.top) + "px";
    el.style.left = Math.round(Math.max(8, Math.min(shell.width - w - 8,
      middle - shell.left - w / 2))) + "px";
  }

  function isOpen() { return !!_pop; }
  function editing() { return !!_pop && !$id("readerNoteForm").hidden; }
  function typed() { return $id("readerNoteText").value.trim(); }
  function dirty() { return editing() && typed() !== ((_pop.item && _pop.item.note) || ""); }

  function hide() {
    if (_pop && _pop.selection) _pop.selection.clear();
    _pop = null;
    var el = $id("readerPop");
    if (el.contains(document.activeElement)) $id("readerShell").focus({ preventScroll: true });
    el.hidden = true;
  }

  /** Put the popup away. A note that was changed is saved first, and the popup
   *  stays when that fails. */
  function close() {
    if (dirty()) submit(); else hide();
  }

  // ---- selecting ----

  /** Called when the selection inside the book's frame settled. */
  function selected(contents) {
    if (editing()) return;
    var sel = contents.window.getSelection();
    var words = sel && sel.rangeCount ? sel.toString().trim() : "";
    if (!words) {
      if (_pop && _pop.selection) hide();
      return;
    }
    var range = sel.getRangeAt(0);
    var view = _host.rendition().views().find({ index: contents.sectionIndex });
    if (!view) return;
    var where = _host.describe(contents, range);
    show({ selection: {
      location: contents.cfiFromRange(range).toString(), text: words.slice(0, MAX_TEXT),
      chapter: where.chapter, percent: where.percent,
      clear: function () { try { sel.removeAllRanges(); } catch (e) { /* frame is gone */ } }
    } }, onScreen(view, Array.prototype.slice.call(range.getClientRects())));
  }

  // ---- changing ----

  /** Store what the popup is about with these changes; resolves to the item. */
  function store(change, keepalive) {
    var pop = _pop, item = pop.item, book = _bookKey;
    if (item) {
      return post("highlight", Object.assign({ id: item.id }, change), keepalive)
        .then(function () { return Object.assign(item, change); });
    }
    var s = pop.selection;
    var made = Object.assign({
      location: s.location, text: s.text, chapter: s.chapter, percent: s.percent, color: _color, note: ""
    }, change);
    return post("highlight", Object.assign({ book: book }, made), keepalive).then(function (data) {
      made.id = data.id;
      if (book === _bookKey) {
        var old = _items.filter(function (i) { return i.id === data.id; })[0];
        if (old && !made.note) made.note = old.note;   // the server keeps it, too
        _items = _items.filter(function (i) { return i.id !== data.id; }).concat(made);
      }
      pop.item = made;
      return made;
    });
  }

  function pickColor(color) {
    _color = color;
    showColor(color);
    // While a note is being written the color goes out together with it.
    if (editing() && !_pop.item) return;
    var pop = _pop;
    store({ color: color }).then(function () {
      refresh();
      if (_pop === pop && pop.selection) hide();
    }, function (err) {
      if (_pop === pop) showColor(pop.item ? pop.item.color : "");
      _host.toast(saveError(err));
    });
  }

  function editNote() {
    var field = $id("readerNoteText");
    field.value = (_pop.item && _pop.item.note) || "";
    text("");
    $id("readerNoteForm").hidden = false;
    $id("readerNoteError").hidden = true;
    place();
    field.focus({ preventScroll: true });
  }

  function submit() {
    if (!dirty()) { hide(); return Promise.resolve(true); }
    var pop = _pop;
    var btn = $id("readerNoteSave");
    btn.disabled = true;
    $id("readerNoteError").hidden = true;
    return store({ note: typed() }).then(function () {
      refresh();
      if (_pop === pop) hide();
      return true;
    }, function (err) {
      if (_pop === pop) {
        $id("readerNoteError").textContent = saveError(err);
        $id("readerNoteError").hidden = false;
        place();
      } else {
        _host.toast(saveError(err));
      }
      return false;
    }).finally(function () { btn.disabled = false; });
  }

  function removeCurrent() {
    var item = _pop.item, btn = $id("readerMarkDelete");
    if (item.note && !btn.classList.contains("is-armed")) {
      btn.classList.add("is-armed");
      btn.textContent = tr("Mit Notiz löschen?", "Delete with note?");
      place();
      return;
    }
    hide();
    post("highlight/delete", { id: item.id }).then(function () {
      _items = _items.filter(function (i) { return i !== item; });
      refresh();
    }, function () {
      _host.toast(tr("Die Markierung konnte nicht gelöscht werden.",
                     "The highlight could not be deleted."));
    });
  }

  function copyCurrent() {
    _host.copy((_pop.item || _pop.selection).text);
    hide();
  }

  // ---- list ----

  function refresh() {
    var cfi = window.ePub ? new window.ePub.CFI() : null;
    _items.sort(function (a, b) {
      try { return cfi.compare(a.location, b.location); } catch (e) { return a.percent - b.percent; }
    });
    draw();
    var list = $id("readerNotes");
    list.textContent = "";
    $id("readerNotesCopy").hidden = !_items.length;
    if (!_items.length) {
      var empty = document.createElement("p");
      empty.className = "mfr-toc-empty";
      empty.textContent = tr("Text im Buch auswählen, um ihn zu markieren oder eine Notiz dazu zu schreiben.",
                             "Select text in the book to highlight it or to add a note.");
      list.appendChild(empty);
    }
    var chapter = null;
    _items.forEach(function (item) {
      if (item.chapter !== chapter) {
        chapter = item.chapter;
        if (chapter) {
          var head = document.createElement("div");
          head.className = "mfr-toc-section";
          head.textContent = chapter;
          list.appendChild(head);
        }
      }
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mfr-toc-item mfr-hl-item mfr-hue--" + item.color;
      var words = document.createElement("span");
      words.className = "mfr-hl-words";
      words.textContent = item.text;
      btn.appendChild(words);
      if (item.note) {
        var note = document.createElement("span");
        note.className = "mfr-hl-note";
        note.textContent = item.note;
        btn.appendChild(note);
      }
      btn.addEventListener("click", function () {
        _host.go(item.location).then(function () { draw(); open(item); });
      });
      list.appendChild(btn);
    });
  }

  /** Popup of a highlight, next to it when it is on the page. */
  function open(item) {
    var drawn = _drawn.filter(function (d) { return d.item === item; })[0];
    show({ item: item }, drawn ? onScreen(drawn.view, drawn.rects) : null);
  }

  function copyAll() {
    var out = [_host.title()], chapter = "";
    _items.forEach(function (item) {
      if (item.chapter && item.chapter !== chapter) {
        chapter = item.chapter;
        out.push(chapter);
      }
      out.push(tr("„", "“") + item.text.replace(/\s+/g, " ") + tr("“", "”") +
               (item.note ? "\n" + tr("Notiz: ", "Note: ") + item.note : ""));
    });
    _host.copy(out.join("\n\n"));
  }

  // ---- leaving ----

  /** May the reader close now? A changed note is saved first and `then` called;
   *  if that failed and was said, the next attempt goes through. */
  function release(then) {
    if (!dirty() || !$id("readerNoteError").hidden) return true;
    submit().then(function (ok) { if (ok) then(); });
    return false;
  }

  /** The page may be about to go away: store the note, leave the form open. */
  function flush() {
    if (!dirty()) return;
    store({ note: typed() }, true).then(refresh, function () { /* still in the form */ });
  }

  function reset() {
    if (dirty()) submit();
    hide();
    _loadSeq++;
    _items = [];
    _drawn = [];
    $id("readerNotes").textContent = "";
  }

  window.MFReaderNotes = {
    setup: setup, load: load, draw: draw, refresh: refresh, at: at, open: open, selected: selected,
    showText: function (value, rect, jump) { show({ text: value, jump: jump }, rect); },
    isOpen: isOpen, close: close, release: release, flush: flush, reset: reset
  };
})();
