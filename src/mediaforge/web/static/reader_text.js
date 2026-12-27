// ============================================================
// MediaForge — eBook reader: text on the page and the search panel
// ============================================================
// What the reader needs to work with running text, for the EPUB engine and
// the PDF text layer alike: finding a phrase, turning a match into a DOM range,
// marking a range on screen. reader.js hands in a small `host` object and owns
// everything about books and pages; nothing here touches the reader's state.

(function () {
  "use strict";

  var MAX_HITS = 300;
  var BEFORE = 30;              // characters of context around a hit
  var AFTER = 50;

  function tr(de, en) { return (typeof t === "function") ? t(de, en) : en; }

  // ---- finding ----

  // Books carry soft hyphens inside words, line breaks between them and
  // typographic quotes; what somebody types has none of the three.
  function pattern(query) {
    var parts = Array.from(query.trim().replace(/\s+/g, " ")).map(function (ch) {
      if (ch === " ") return "\\s+";
      if (ch === "'" || ch === "’") return "['’‘‚]";
      if (ch === '"') return '["“”„«»]';
      return ch.replace(/[.*+?^${}()|[\]\\\/-]/g, "\\$&");
    });
    return new RegExp(parts.join("\\u00AD*"), "gi");
  }

  function matches(text, re, max) {
    var out = [], m;
    re.lastIndex = 0;
    while (out.length < max && (m = re.exec(text))) out.push([m.index, m.index + m[0].length]);
    return out;
  }

  var BLOCKS = /^(p|div|li|h[1-6]|td|th|dt|dd|section|article|aside|blockquote|figcaption|pre|br|hr|tr)$/i;

  /** The text under root as one string, and where each text node starts in it.
   *  Blocks are kept apart by a space, so words never run into each other. */
  function indexText(root) {
    var text = "", nodes = [], starts = [];
    (function walk(el) {
      for (var n = el.firstChild; n; n = n.nextSibling) {
        if (n.nodeType === 3) {
          nodes.push(n);
          starts.push(text.length);
          text += n.data;
        } else if (n.nodeType === 1 && !/^(script|style)$/i.test(n.localName)) {
          var block = BLOCKS.test(n.localName);
          if (block) text += " ";
          walk(n);
          if (block) text += " ";
        }
      }
    })(root);
    return { text: text, nodes: nodes, starts: starts };
  }

  function rangeOf(index, from, to) {
    var first = 0;
    while (first + 1 < index.starts.length && index.starts[first + 1] <= from) first++;
    var last = first;
    while (last + 1 < index.starts.length && index.starts[last + 1] < to) last++;
    var range = index.nodes[first].ownerDocument.createRange();
    range.setStart(index.nodes[first], Math.min(from - index.starts[first], index.nodes[first].length));
    range.setEnd(index.nodes[last], Math.min(to - index.starts[last], index.nodes[last].length));
    return range;
  }

  function excerpt(text, hit) {
    var clean = function (s) { return s.replace(/\u00AD/g, "").replace(/\s+/g, " "); };
    // Whole words, unless one is longer than all the context.
    var from = Math.max(0, hit[0] - BEFORE), to = Math.min(text.length, hit[1] + AFTER);
    if (from) from += (text.slice(from, hit[0]).match(/^\S*\s/) || [""])[0].length;
    if (to < text.length) to -= (text.slice(hit[1], to).match(/\s\S*$/) || [""])[0].length;
    return {
      before: (from ? "…" : "") + clean(text.slice(from, hit[0])).replace(/^\s/, ""),
      hit: clean(text.slice(hit[0], hit[1])),
      after: clean(text.slice(hit[1], to)) + (to < text.length ? "…" : "")
    };
  }

  // ---- marking ----

  /** The line boxes of the text in a range. Range.getClientRects() also names
   *  the box of every paragraph that lies inside, which would fill the page. */
  function textRects(range) {
    var out = [];
    var root = range.commonAncestorContainer;
    var doc = root.ownerDocument || root;
    var walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (var n = root.nodeType === 3 ? root : walker.nextNode(); n; n = walker.nextNode()) {
      if (!range.intersectsNode(n)) continue;
      var part = doc.createRange();
      part.selectNodeContents(n);
      if (n === range.startContainer) part.setStart(n, range.startOffset);
      if (n === range.endContainer) part.setEnd(n, range.endOffset);
      if (!part.toString().trim()) continue;
      Array.prototype.forEach.call(part.getClientRects(), function (r) { if (r.width > 0) out.push(r); });
    }
    return out;
  }

  /** Lay boxes over a range. `left`/`top`: where the range's coordinate system
   *  has the top left corner of `parent`. */
  function paint(parent, range, className, left, top) {
    var el = document.createElement("div");
    el.className = "mfr-marks " + className;
    var rects = textRects(range);
    rects.forEach(function (r) {
      var box = document.createElement("i");
      box.style.cssText = "left:" + (r.left - left) + "px;top:" + (r.top - top) + "px;width:" +
        r.width + "px;height:" + r.height + "px";
      el.appendChild(box);
    });
    parent.appendChild(el);
    return { el: el, rects: rects };
  }

  /** Mark a range for a moment. */
  function flash(parent, range, left, top) {
    var mark = paint(parent, range, "mfr-marks--hit", left, top);
    setTimeout(function () { mark.el.remove(); }, 3000);
  }

  // ---- search panel ----

  var _host = null;             // {parts, find, go} from reader.js
  var _run = 0;                 // bumped to cancel the search that is running
  var _timer = null;
  var _count = 0;

  function $id(id) { return document.getElementById(id); }

  function setup(host) {
    _host = host;
    var input = $id("readerSearchInput");
    input.addEventListener("input", function () {
      cancel();
      _timer = setTimeout(start, 250);
    });
    input.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter" || ev.isComposing) return;
      ev.preventDefault();
      if (_timer) { cancel(); start(); return; }
      step(ev.shiftKey ? -1 : 1);
    });
  }

  /** Enter walks through the hits without leaving the field. */
  function step(dir) {
    var all = Array.prototype.slice.call($id("readerSearchResults").querySelectorAll("button"));
    if (!all.length) return;
    var at = all.findIndex(function (b) { return b.classList.contains("is-current"); });
    var to = all[at < 0 ? 0 : (at + dir + all.length) % all.length];
    to.scrollIntoView({ block: "nearest" });
    to.click();
  }

  function cancel() {
    _run++;
    clearTimeout(_timer);
    _timer = null;
  }

  function reset() {
    cancel();
    $id("readerSearchInput").value = "";
    $id("readerSearchResults").textContent = "";
    $id("readerSearchStatus").textContent = "";
  }

  function countText(more) {
    if (_count >= MAX_HITS) {
      return tr("Nur die ersten " + MAX_HITS + " Treffer. Ein genauerer Begriff hilft.",
                "Only the first " + MAX_HITS + " hits. A more exact phrase helps.");
    }
    if (more) return _count ? tr(_count + " Treffer, sucht weiter…", _count + " hits, still searching…")
                            : tr("Sucht…", "Searching…");
    if (!_count) return tr("Nichts gefunden.", "Nothing found.");
    return _count === 1 ? tr("1 Treffer", "1 hit") : tr(_count + " Treffer", _count + " hits");
  }

  function start() {
    _timer = null;
    var mine = ++_run;
    var query = $id("readerSearchInput").value.trim();
    var list = $id("readerSearchResults");
    var status = $id("readerSearchStatus");
    list.textContent = "";
    status.textContent = "";
    _count = 0;
    // One letter is half the book, except where one letter is a word.
    if (!query || (query.length < 2 && query.charCodeAt(0) < 0x2e80)) return;
    var re = pattern(query);
    var total = _host.parts();
    var group = "";
    status.textContent = countText(true);

    function next(i) {
      if (mine !== _run) return;
      if (i >= total || _count >= MAX_HITS) { status.textContent = countText(false); return; }
      _host.find(i, re, MAX_HITS - _count).then(function (hits) {
        if (mine !== _run) return;
        hits.forEach(function (hit) {
          if (hit.group !== group) {
            group = hit.group;
            var head = document.createElement("div");
            head.className = "mfr-toc-section";
            head.textContent = group;
            list.appendChild(head);
          }
          list.appendChild(row(hit));
        });
        _count += hits.length;
        status.textContent = countText(true);
      }, function () { /* an unreadable part is skipped */ }).then(function () { next(i + 1); });
    }
    next(0);
  }

  function row(hit) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mfr-toc-item";
    var mark = document.createElement("mark");
    mark.textContent = hit.excerpt.hit;
    btn.append(hit.excerpt.before, mark, hit.excerpt.after);
    btn.addEventListener("click", function () {
      var old = $id("readerSearchResults").querySelector(".is-current");
      if (old) old.classList.remove("is-current");
      btn.classList.add("is-current");
      _host.go(hit);
    });
    return btn;
  }

  window.MFReaderText = {
    pattern: pattern, matches: matches, indexText: indexText, rangeOf: rangeOf, excerpt: excerpt,
    paint: paint, flash: flash,
    setupSearch: setup, resetSearch: reset
  };
})();
