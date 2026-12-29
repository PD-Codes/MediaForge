// ============================================================
// MediaForge — eBook reader
// ============================================================
// A full-screen overlay, built to the same rules as the video player
// (static/player.js): the markup lives in base.html so any page can open it,
// `openReader()` / `closeReader()` are the whole public surface, and the body
// gets a class while it is open so the page behind stops animating.
//
// Three engines behind one set of controls:
//   PDF          -> pdf.js, one canvas per page, rendered on demand
//   EPUB         -> epub.js, paginated or scrolled, reflows to the viewport
//   COMIC        -> CBZ/CBR/CBT/CB7/CBA, one image per page, served by the
//                   server out of the archive and turned like a printed book
//                   (or scrolled as one strip); ext "online" reads a chapter
//                   the same way that is not on disk, its URL being the path
// MOBI/AZW3 are converted to EPUB by the server first.
//
// Finding text and marking it on the page is in reader_text.js, highlights,
// notes and the popup in reader_notes.js; both are loaded before this file.
//
// Reading position is per account and keyed by the BOOK, not by the file, so
// starting a novel as EPUB and continuing in the PDF keeps your place.

(function () {
  "use strict";

  var SAVE_INTERVAL = 5000;     // how often a position is written back
  var PDF_RENDER_AHEAD = 2;     // pages kept rendered around the current one
  // Formats the server converts to EPUB before the reader can show them.
  var CONVERTIBLE = ["mobi", "azw3", "azw"];
  // Comic archives: a zip/rar/tar/7z of images with a different extension.
  var COMIC_EXTS = ["cbz", "cbr", "cbt", "cb7", "cba"];
  // Pages fetched ahead of the one on screen, in the same spirit as
  // PDF_RENDER_AHEAD: enough that a page turn is instant, two at a time as
  // well, few enough that a 300-page comic never asks for 300 images.
  var COMIC_PRELOAD = 4;

  var _open = false;
  // Bumped by every openReader(). Work that finishes later (the saved position,
  // a library that is still loading) only continues while it still belongs to
  // the book on screen: _open alone cannot tell "closed and reopened with
  // another book" from "still the same book".
  var _openSeq = 0;
  var _kind = "";               // "pdf" | "epub" | "comic"
  var _bookKey = "";
  var _title = "";
  var _saveTimer = null;
  var _lastSaved = null;        // {body, done} of the last position sent (see savePosition)
  var _pdf = null;              // pdf.js document
  var _pdfPage = 1;
  var _pdfScale = 1;            // CSS pixels per PDF point
  var _pdfZoom = "";            // "width" | "page" | percent of the printed size
  var _pdfFirst = null;         // [width, height] of page 1 in points
  var _pdfRendering = {};       // page -> {task, canvas, cancelled} while it is being painted
  var _pdfPainted = {};         // page -> {canvas, scale}, for every canvas that holds a bitmap
  var _book = null;             // epub.js Book
  var _rendition = null;
  var _epubLocation = "";
  var _percent = 0;
  var _prefs = null;
  var _comicPath = "";          // absolute path of the archive, for the API
  var _comicCount = 0;
  var _comicPage = 0;           // 0-based index of the (lower) page on screen
  var _comicPreload = {};       // index -> detached Image, warming the cache
  var _comicSizes = [];         // index -> [width, height], as far as they are known
  // Display only -- the reading position never lives here, it lives in the
  // reading API like every other format's.
  var _comicPrefs = { mode: "single", cover: "alone", fit: "height", zoom: "100", dir: "auto",
                      theme: "dark", strip: 0, pace: 3 };
  var _comicRtl = false;        // what the file or its location says, for dir "auto"
  var _comicStrip = false;      // the file says it is a strip
  var _comicPick = "";          // layout picked by hand while reading strip files
  var _path = "";
  var _online = false;          // pages come from /api/reading-source, not from a file
  var _onlineNear = {};         // {next, prev} as the pages answer named them
  var _chapters = [];           // [{path, ext, title, key, label}] in reading order
  var _entered = "";            // how another chapter led here: "next" | "prev" | "pick"

  function $id(id) { return document.getElementById(id); }
  function esc(s) { return (window.mfEscape || String)(s == null ? "" : s); }
  function tr(de, en) { return (typeof t === "function") ? t(de, en) : en; }

  // ---- preferences (per account, same channel as the library layout) ----

  var PREF_DEFAULTS = {
    reader_font: "100",          // text size, percent
    reader_theme: "dark",
    reader_flow: "paginated",
    reader_face: "serif",        // serif | sans | original (the book's own)
    reader_lead: "1.65",         // line height
    reader_width: "44",          // reading measure, rem
    reader_pages: "",            // one | two, "" = whatever the window has room for
    reader_pdf_dark: "0"
  };

  var FACE_STACKS = {
    serif: '"Iowan Old Style", "Palatino Linotype", Palatino, "Book Antiqua", Charter, ' +
           '"Bitstream Charter", Georgia, "Liberation Serif", "Nimbus Roman", "Times New Roman", serif',
    sans:  'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Liberation Sans", ' +
           '"Helvetica Neue", Arial, sans-serif'
  };

  function loadPrefs() {
    var prefs = window._USER_PREFS || {};
    _prefs = {};
    Object.keys(PREF_DEFAULTS).forEach(function (key) {
      var value = prefs[key];
      if (value === undefined || value === null || value === "") {
        try { value = localStorage.getItem("mf-" + key); } catch (e) { value = null; }
      }
      _prefs[key] = value || PREF_DEFAULTS[key];
    });
    loadComicPrefs();
    loadPdfZoom();
  }

  function savePref(key, value) {
    _prefs[key] = String(value);
    try { localStorage.setItem("mf-" + key, String(value)); } catch (e) { /* private mode */ }
    if (typeof window.mfSaveUserPref === "function") {
      var patch = {};
      patch[key] = String(value);
      window.mfSaveUserPref(patch);
    }
  }

  // ---- position ----

  function loadPosition(bookKey) {
    return fetch("/api/reading/get?book=" + encodeURIComponent(bookKey))
      .then(function (r) { return r.ok ? r.json() : {}; })
      .catch(function () { return {}; });
  }

  function savePosition(unloading) {
    // Only once the book is on screen, which is where the save timer starts:
    // until then a PDF still reports page 1, and closing one that was still
    // loading overwrote the saved position with the first page.
    if (!_open || !_bookKey || !_saveTimer) return Promise.resolve();
    if (!currentLocation()) return Promise.resolve();
    var body = positionBody();
    // Unchanged since the last save: skip it. Resting on one page used to send
    // the same position every five seconds. When the page is going away, only
    // a save the server already confirmed counts -- one still in flight may be
    // dropped together with the page.
    var last = _lastSaved;
    if (last && last.body === body && (last.done || !unloading)) return Promise.resolve();
    var mark = { body: body, done: false };
    _lastSaved = mark;
    return postPosition(body, unloading).then(function (ok) {
      // Not stored: forget it, so the next tick sends it again instead of
      // skipping it as unchanged.
      if (ok) mark.done = true;
      else if (_lastSaved === mark) _lastSaved = null;
    });
  }

  function positionBody() {
    return JSON.stringify({ book: _bookKey, location: currentLocation(), percent: _percent, kind: _kind });
  }

  // POST one position; resolves to whether it went out (or was accepted).
  // While the tab is being hidden or the page unloaded, a normal request can
  // be dropped together with the page -- sendBeacon is made for that moment.
  // The route reads JSON only, hence the typed Blob; a browser that refuses a
  // beacon of that type gets fetch with keepalive instead, same body.
  function postPosition(body, unloading) {
    var url = "/api/reading/save";
    if (unloading && navigator.sendBeacon) {
      try {
        if (navigator.sendBeacon(url, new Blob([body], { type: "application/json" }))) {
          return Promise.resolve(true);
        }
      } catch (e) { /* refused: fetch below */ }
    }
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body,
      keepalive: !!unloading
    }).then(function (r) { return r.ok; },
            function () { return false; /* a lost position must never interrupt reading */ });
  }

  function startSaveTimer() {
    stopSaveTimer();
    _saveTimer = setInterval(savePosition, SAVE_INTERVAL);
    syncSeek();
  }
  function stopSaveTimer() {
    if (_saveTimer) { clearInterval(_saveTimer); _saveTimer = null; }
  }

  // ---- shell ----

  // ---- chrome ----
  // The bars fade out while reading and return on any sign of a reader: a
  // mouse move, a tap, a key, the settings panel opening. The idle timer is
  // long enough that a slow reader is never left hunting for the controls.
  // Over a comic they lie on the picture, so there they only come when asked
  // for: see onComicPointer() and onComicClick().
  var IDLE_MS = 2800;
  var _idleTimer = null;

  /** Moments in which the reader is looking AT the controls. */
  function chromeHeld() {
    return ["readerSheet", "readerToc", "readerStatus"].some(function (id) { return !$id(id).hidden; }) ||
      _seeking || window.MFReaderNotes.isOpen();
  }

  function wakeChrome() {
    var shell = $id("readerShell");
    if (!shell) return;
    shell.classList.remove("is-idle");
    if (_idleTimer) clearTimeout(_idleTimer);
    _idleTimer = setTimeout(function () {
      if (!_open) return;
      // Not from under the pointer either. On a touch screen a tapped button
      // keeps counting as hovered.
      if (chromeHeld() || (window.matchMedia("(hover: hover)").matches &&
                           shell.querySelector(".mfr-head:hover, .mfr-foot:hover"))) wakeChrome();
      else shell.classList.add("is-idle");
    }, IDLE_MS);
  }

  function hideChrome() {
    if (!chromeHeld()) $id("readerShell").classList.add("is-idle");
  }

  function setStatus(html, isError) {
    var el = $id("readerStatus");
    if (!el) return;
    el.innerHTML = html || "";
    el.hidden = !html;
    el.classList.toggle("is-error", !!isError);
  }

  /** The paper for text and the background of comics are two choices. */
  function paper() { return _kind === "comic" ? _comicPrefs.theme : _prefs.reader_theme; }

  function applyTheme() {
    var overlay = $id("readerOverlay");
    if (overlay) overlay.setAttribute("data-reader-theme", paper());
    var buttons = document.querySelectorAll("#readerThemes [data-theme]");
    Array.prototype.forEach.call(buttons, function (b) {
      b.classList.toggle("active", b.getAttribute("data-theme") === paper());
    });
    if (_rendition) applyEpubStyles();
  }

  var PALETTES = {
    dark:  { color: "#e8e8f0", background: "#14141c", link: "#a78bfa" },
    sepia: { color: "#453a2e", background: "#f4ecd8", link: "#7c5c2e" },
    light: { color: "#1b1b20", background: "#fdfdfb", link: "#5b3fd0" }
  };

  // Everything that carries running text. Naming them one by one rather than
  // using `*` is deliberate: `*` would also hit <html>, <head> and <img>, and
  // a font-size on an image container is a resizing bug waiting to happen.
  var TEXT_SELECTOR = "p, div, span, li, dd, dt, td, th, blockquote, section, " +
                      "article, figcaption, em, strong, i, b, small, sub, sup, a";

  var STYLE_ID = "mf-reader-style";

  /** The stylesheet pushed into the book's own document. */
  function readerRules() {
    var palette = PALETTES[_prefs.reader_theme] || PALETTES.dark;
    var stack = FACE_STACKS[_prefs.reader_face];
    var size = parseInt(_prefs.reader_font, 10) || 100;
    var lead = _prefs.reader_lead;
    var rules = [
      // Mobile Safari and Chrome on Android silently scale text in a frame
      // they consider too narrow, which fights every size the reader picks.
      "html { -webkit-text-size-adjust: none; text-size-adjust: none; }",
      "html, body { background: " + palette.background + " !important; " +
        "color: " + palette.color + " !important; }",
      // The size is set once, on <body>, and every descendant is pushed back to
      // "same as my parent". That is what makes the setting actually do
      // something: publishers routinely set `font-size: 11pt` on <p>, and an
      // absolute size on the paragraph ignores anything set further up -- which
      // is why raising the size appeared to change nothing at all.
      "body { font-size: " + size + "% !important; line-height: " + lead + " !important; }",
      TEXT_SELECTOR + " { font-size: 100% !important; line-height: " + lead + " !important; " +
        "color: " + palette.color + " !important; }",
      // Headings keep a hierarchy, but a relative one, so they scale with the
      // body instead of staying at whatever the publisher hard-coded.
      "h1 { font-size: 1.7em !important; } h2 { font-size: 1.45em !important; }",
      "h3 { font-size: 1.25em !important; } h4 { font-size: 1.1em !important; }",
      "h5, h6 { font-size: 1em !important; }",
      "h1, h2, h3, h4, h5, h6 { color: " + palette.color + " !important; line-height: 1.25 !important; }",
      "a, a * { color: " + palette.link + " !important; }",
      // A fixed-width image in a reflowed column is the one thing that can push
      // a page sideways and hide the text under it.
      "img, svg, video, table { max-width: 100% !important; height: auto !important; }"
    ];
    // epub.js caps the height of pictures as well, but only after it has worked
    // out which page to show; a cap that comes that late moves the text on.
    if (_prefs.reader_flow !== "scrolled") {
      rules.push("img, svg { max-height: calc((100vh - 40px) * .95) !important; }");
    }
    if (stack) {
      rules.push("body, " + TEXT_SELECTOR + ", h1, h2, h3, h4, h5, h6 { " +
                 "font-family: " + stack + " !important; }");
      // Code is the exception a reading font must not swallow: alignment in a
      // listing carries meaning that a proportional face destroys.
      rules.push("pre, code, kbd, samp, tt { font-family: ui-monospace, SFMono-Regular, " +
                 'Menlo, Consolas, "Liberation Mono", monospace !important; }');
    }
    return rules.join("\n");
  }

  /** Put (or refresh) that stylesheet inside one rendered section. */
  function injectStyles(contents) {
    try {
      var doc = contents && contents.document;
      if (!doc || !doc.head) return;
      var el = doc.getElementById(STYLE_ID);
      if (!el) {
        el = doc.createElement("style");
        el.id = STYLE_ID;
        // Last in <head> so it wins on equal specificity even before
        // !important is considered.
        doc.head.appendChild(el);
      }
      el.textContent = readerRules();
    } catch (e) { /* the document can go away mid-update */ }
  }

  function applyEpubStyles() {
    if (!_rendition) return;
    var palette = PALETTES[_prefs.reader_theme] || PALETTES.dark;
    // epub.js's own override still runs, but only for the two properties that
    // must be right in the very first painted frame -- it is applied while a
    // section is being set up, before there is a document to inject into, and
    // without it a dark book flashes white for one frame.
    try {
      _rendition.themes.override("color", palette.color, true);
      _rendition.themes.override("background", palette.background, true);
    } catch (e) { /* older epub.js */ }
    // The real work: a stylesheet inside the book's document. themes.override
    // only ever writes `body { ... }`, and a publisher rule on `p` beats it on
    // specificity -- which is exactly why typeface and size did nothing on the
    // books that name their own.
    var contents = [];
    try { contents = _rendition.getContents() || []; } catch (e) { contents = []; }
    if (contents && !contents.length && contents.document) contents = [contents];
    Array.prototype.forEach.call(contents, injectStyles);
  }

  // Two pages need this much width, and this much to be chosen without asking.
  var TWO_PAGES_MIN_W = 700;
  var TWO_PAGES_AUTO_W = 960;
  var _twoPages = false;

  function applyLayout() {
    var shell = $id("readerShell");
    var width = $id("readerStage").clientWidth;
    var asked = _prefs.reader_pages;
    _twoPages = _kind === "epub" && _prefs.reader_flow !== "scrolled" &&
      (asked ? asked === "two" && width >= TWO_PAGES_MIN_W
             : width >= TWO_PAGES_AUTO_W && window.innerWidth > window.innerHeight);
    shell.style.setProperty("--mfr-measure", _prefs.reader_width + "rem");
    shell.classList.toggle("is-two", _twoPages);
  }

  // The place that size, face, page and window changes keep on screen. Each of
  // them starts the page somewhere else, always a little earlier; were the
  // start of the page the place to keep, a few changes in a row would walk
  // backwards through the book. So it only moves when the reader does.
  var _anchor = "";
  var _anchorHeld = false;

  /** Show a place because the reader wants to be there. */
  function showEpub(target) {
    _anchorHeld = false;
    _anchor = target;
    return _rendition.display(target);
  }

  function keepEpubPlace() {
    if (_anchor) _rendition.display(_anchor).catch(function () {});
  }

  /** Fit the book to the room it has now, at the same place in the text. */
  function layoutEpub() {
    applyLayout();
    if (!_rendition || !_saveTimer) return;
    _anchorHeld = true;
    _rendition.spread(_twoPages ? "always" : "none");
    _rendition.resize();
    keepEpubPlace();
  }

  function restyleEpub() {
    if (!_rendition) return;
    _anchorHeld = true;
    applyEpubStyles();
    // epub.js does not notice that the text needs more pages now, and the end of
    // the chapter would be out of reach.
    _rendition.views().forEach(function (view) { view.expand(); });
    keepEpubPlace();
    window.MFReaderNotes.draw();
  }

  var _chapterLabel = "";

  function updateProgressUi() {
    var label = $id("readerProgressLabel");
    var chapter = $id("readerChapter");
    var pct = Math.max(0, Math.min(100, Math.round(_percent)));
    syncSeek();
    // Back on the page that was left, or the jump never left it.
    if (_back && currentLocation() === _back.location) forgetPlace();
    if (label) {
      if (_kind === "pdf" && _pdf) label.textContent = _pdfPage + " / " + _pdf.numPages;
      else if (_kind === "comic" && _comicCount) label.textContent = comicPageLabel();
      else label.textContent = pct + "%";
    }
    // Where you are beats how far you are: a chapter name is the answer to
    // "where was I", a percentage is only the answer to "how much is left".
    if (chapter) chapter.textContent = _chapterLabel || (_chapters.length > 1 && (chapterHere() || {}).label) || "";
    syncMarkState();
  }

  // ---- PDF ----

  function pdfWorkerReady() {
    if (!window.pdfjsLib) return false;
    if (!window.pdfjsLib.GlobalWorkerOptions.workerSrc) {
      window.pdfjsLib.GlobalWorkerOptions.workerSrc = "/static/pdf.worker.min.js";
    }
    return true;
  }

  // Pages this far beyond the render window give their canvas back. A painted
  // page holds width x height x 4 bytes at the device pixel ratio -- 10 to 20
  // MB for an A4 page on a phone -- and iOS Safari caps the canvas memory of a
  // whole tab: keeping every page ever painted is what turned long PDFs blank
  // halfway through, or crashed the tab. The margin keeps a page that was just
  // scrolled past from being painted again right away.
  var PDF_KEEP_EXTRA = 2;
  // The same limit for a single page, which zooming would run into: beyond this
  // a page is painted smaller than its box, a little soft instead of blank.
  var PDF_MAX_PIXELS = 10e6;

  function pdfBox(num) { return $id("readerPdf").querySelector('[data-page="' + num + '"]'); }

  function renderPdfPage(num) {
    if (!_pdf || num < 1 || num > _pdf.numPages) return;
    var box = pdfBox(num);
    var painted = _pdfPainted[num];
    if (!box || (painted && painted.scale === _pdfScale) || _pdfRendering[num]) return;
    // One job per page, cancellable at any point (cancelPdfRender): before
    // getPage() answers nothing gets painted at all, after it the RenderTask
    // is cancelled and pdf.js lets go of the canvas at once.
    var job = { task: null, canvas: null, cancelled: false };
    var scale = _pdfScale;
    _pdfRendering[num] = job;
    _pdf.getPage(num).then(function (page) {
      if (job.cancelled) return;
      var size = page.getViewport({ scale: 1 });
      sizePdfBox(num, box, size);
      var pixels = Math.min(scale * (window.devicePixelRatio || 1),
                            Math.sqrt(PDF_MAX_PIXELS / (size.width * size.height)));
      var viewport = page.getViewport({ scale: pixels });
      // Painted beside the page and swapped in when done: until then zooming
      // shows the old picture stretched instead of a white sheet.
      var canvas = job.canvas = document.createElement("canvas");
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      job.task = page.render({ canvasContext: canvas.getContext("2d"), viewport: viewport });
      return Promise.all([job.task.promise, renderPdfText(num, box, page)]).then(function () {
        if (job.cancelled) return;
        job.canvas = null;
        var old = _pdfPainted[num];
        _pdfPainted[num] = { canvas: canvas, scale: scale };
        box.insertBefore(canvas, box.firstChild);
        if (old) freeCanvas(old.canvas);
        // The pixels are on the canvas; what pdf.js kept to draw them (the
        // operator list, decoded images) is only needed for the next paint.
        try { page.cleanup(); } catch (e) { /* nothing to free */ }
      });
    }).catch(function () {
      // Includes the RenderingCancelledException of a cancelled job -- the
      // expected outcome of scrolling on, nothing to report.
    }).then(function () {
      if (_pdfRendering[num] === job) delete _pdfRendering[num];
    });
  }

  // Selectable text over the picture. It scales with --scale-factor alone, so
  // it is built once per page and survives zooming.
  function renderPdfText(num, box, page) {
    if (box.querySelector(".mfr-pdf-text")) return Promise.resolve();
    var layer = document.createElement("div");
    layer.className = "mfr-pdf-text";
    box.appendChild(layer);
    return page.getTextContent().then(function (content) {
      if (!layer.isConnected) return;
      return window.pdfjsLib.renderTextLayer({
        textContentSource: content, container: layer, viewport: page.getViewport({ scale: _pdfScale })
      }).promise.then(function () {
        layer.setAttribute("data-ready", "1");
        showPdfHit();
      });
    }).catch(function () { /* the picture is still readable */ });
  }

  // Zero size frees the bitmap at once; iOS Safari only lets go of it this way.
  function freeCanvas(canvas) {
    canvas.width = 0;
    canvas.height = 0;
    canvas.remove();
  }

  function cancelPdfRender(num) {
    var job = _pdfRendering[num];
    if (!job) return;
    job.cancelled = true;
    if (job.task) { try { job.task.cancel(); } catch (e) { /* already settled */ } }
    if (job.canvas) freeCanvas(job.canvas);
    delete _pdfRendering[num];
  }

  // The box keeps the page's place; without its bitmap it is painted again
  // when it comes back.
  function releasePdfCanvas(num) {
    var painted = _pdfPainted[num];
    if (!painted) return;
    var layer = painted.canvas.parentNode && painted.canvas.parentNode.querySelector(".mfr-pdf-text");
    if (layer) layer.remove();
    freeCanvas(painted.canvas);
    delete _pdfPainted[num];
  }

  function renderPdfWindow() {
    if (!_pdf || !_pdfFirst) return;
    // Zoomed in, a neighbor is further away and heavier; zoomed out, more
    // pages are on screen than the usual two around the current one.
    var seen = $id("readerPdf").clientHeight / (_pdfFirst[1] * _pdfScale);
    var ahead = seen < 0.6 ? 1 : Math.max(PDF_RENDER_AHEAD, Math.ceil(seen / 2) + 1);
    var keep = ahead + (seen < 0.6 ? 1 : PDF_KEEP_EXTRA);
    // Out of range first: a fast scroll also stops paints nobody will see.
    Object.keys(_pdfRendering).forEach(function (key) {
      if (Math.abs(key - _pdfPage) > keep) cancelPdfRender(key);
    });
    Object.keys(_pdfPainted).forEach(function (key) {
      if (Math.abs(key - _pdfPage) > keep) releasePdfCanvas(key);
    });
    for (var n = _pdfPage - ahead; n <= _pdfPage + ahead; n++) renderPdfPage(n);
  }

  // Scrolling programmatically fires the same scroll event a reader's own
  // scrolling does, and the handler would immediately recompute the page from
  // a position the browser has not finished animating to -- which is what sent
  // a restored position back to page 1.
  var _suppressScroll = 0;

  function pdfGoTo(num, smooth) {
    if (!_pdf) return;
    num = Math.max(1, Math.min(_pdf.numPages, num));
    var near = Math.abs(num - _pdfPage) <= 1;
    _pdfPage = num;
    _percent = (num / _pdf.numPages) * 100;
    var box = pdfBox(num);
    if (box) {
      var still = smooth === false || !near ||
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      _suppressScroll = Date.now() + (still ? 150 : 700);
      $id("readerPdf").scrollTo({ top: box.offsetTop - 12, behavior: still ? "instant" : "smooth" });
    }
    renderPdfWindow();
    updateProgressUi();
  }

  // Every page box has its true size before a single page is painted, so the
  // scroll offset of page N is right from the start. Page 1 stands in for all
  // of them until a page with another format is loaded.
  function sizePdfBox(num, box, size) {
    var width = "calc(var(--scale-factor) * " + size.width + "px)";
    if (box.style.width === width && box.getAttribute("data-h") === String(size.height)) return;
    var host = $id("readerPdf");
    var before = box.offsetHeight;
    box.style.width = width;
    box.style.height = "calc(var(--scale-factor) * " + size.height + "px)";
    box.setAttribute("data-h", size.height);
    if (num < _pdfPage && before) host.scrollTop += box.offsetHeight - before;
  }

  // ---- zoom ----
  // Kept per browser, not per account, like the comic's: how large a page has
  // to be is a question of the screen in front of you.

  var PDF_UNIT = 96 / 72;       // CSS pixels per point at 100 %
  var PDF_ZOOM_MIN = 40;
  var PDF_ZOOM_MAX = 500;

  function loadPdfZoom() {
    var stored = "";
    try { stored = localStorage.getItem("mf-pdf-zoom") || ""; } catch (e) { /* private mode */ }
    _pdfZoom = stored === "width" || stored === "page" || parseInt(stored, 10) > 0
      ? stored : (window.innerWidth < 900 ? "width" : "110");
  }

  function pdfPercent() { return Math.round(_pdfScale / PDF_UNIT * 100); }

  function setPdfZoom(zoom, at) {
    if (zoom !== "width" && zoom !== "page") {
      zoom = String(Math.max(PDF_ZOOM_MIN, Math.min(PDF_ZOOM_MAX, zoom)));
    }
    _pdfZoom = zoom;
    try { localStorage.setItem("mf-pdf-zoom", zoom); } catch (e) { /* private mode */ }
    applyPdfZoom(at);
    if (zoom === "page") pdfGoTo(_pdfPage, false);
  }

  function stepPdfZoom(delta) {
    if (delta === "reset") { setPdfZoom(100); return; }
    setPdfZoom(Math.round(pdfPercent() / 10) * 10 + delta);
  }

  var _pdfPaintTimer = null;

  /** Bring the pages to the size _pdfZoom asks for. What is at `at` (a point in
   *  the stage, its middle by default) stays there. */
  function applyPdfZoom(at) {
    var host = $id("readerPdf");
    if (!_pdf || !_pdfFirst) return;
    var box = pdfBox(_pdfPage);
    var w = parseFloat((/([\d.]+)px/.exec(box.style.width) || [])[1]) || _pdfFirst[0];
    var h = parseFloat(box.getAttribute("data-h")) || _pdfFirst[1];
    var wide = (host.clientWidth - 24) / w;
    var scale = _pdfZoom === "width" ? wide
      : _pdfZoom === "page" ? Math.min(wide, (host.clientHeight - 24) / h)
      : _pdfZoom / 100 * PDF_UNIT;
    if (scale > 0 && scale !== _pdfScale) {
      at = at || { x: host.clientWidth / 2, y: host.clientHeight / 2 };
      var x = host.scrollLeft + at.x, y = host.scrollTop + at.y;
      while (box.previousElementSibling && box.offsetTop > y) box = box.previousElementSibling;
      while (box.nextElementSibling && box.nextElementSibling.offsetTop <= y) box = box.nextElementSibling;
      var partX = (x - box.offsetLeft) / box.offsetWidth, partY = (y - box.offsetTop) / box.offsetHeight;
      Object.keys(_pdfRendering).forEach(cancelPdfRender);
      _pdfScale = scale;
      host.style.setProperty("--scale-factor", scale);
      _suppressScroll = Date.now() + 150;
      host.scrollTop = box.offsetTop + partY * box.offsetHeight - at.y;
      host.scrollLeft = box.offsetLeft + partX * box.offsetWidth - at.x;
      // Painting waits for the end of the gesture.
      clearTimeout(_pdfPaintTimer);
      _pdfPaintTimer = setTimeout(renderPdfWindow, 180);
    }
    syncSheet();
  }

  function pointIn(host, x, y) {
    var box = host.getBoundingClientRect();
    return { x: x - box.left, y: y - box.top };
  }

  function onPdfWheel(ev) {
    if (!ev.ctrlKey && !ev.metaKey) return;
    ev.preventDefault();
    var by = Math.exp(-Math.max(-50, Math.min(50, ev.deltaY)) / 300);
    setPdfZoom(pdfPercent() * by, pointIn(this, ev.clientX, ev.clientY));
  }

  var _pinch = null;            // {gap, percent} while two fingers are down

  function touchGap(ev) {
    return Math.hypot(ev.touches[0].clientX - ev.touches[1].clientX,
                      ev.touches[0].clientY - ev.touches[1].clientY);
  }

  function onPdfTouch(ev) {
    if (ev.touches.length !== 2) { _pinch = null; return; }
    if (ev.type === "touchstart") { _pinch = { gap: touchGap(ev), percent: pdfPercent() }; return; }
    if (!_pinch || !_pinch.gap) return;
    ev.preventDefault();
    setPdfZoom(_pinch.percent * touchGap(ev) / _pinch.gap, pointIn(this,
      (ev.touches[0].clientX + ev.touches[1].clientX) / 2,
      (ev.touches[0].clientY + ev.touches[1].clientY) / 2));
  }

  // The pages of a PDF scroll, so nothing lies over their edges. On a touch
  // screen a tap there still turns the page.
  function onPdfClick(ev) {
    if (!window.matchMedia("(pointer: coarse)").matches || !document.getSelection().isCollapsed) return;
    var side = tapSide(pointIn(this, ev.clientX, 0).x, this.clientWidth);
    if (side < 0) prev(); else if (side > 0) next();
  }

  // ---- text ----

  // The text of one page exactly as its text layer spells it: the n-th match
  // in here is the n-th match on the page.
  function pdfPageText(num) {
    return _pdf.getPage(num).then(function (page) { return page.getTextContent(); })
      .then(function (content) {
        return content.items.map(function (item) {
          return item.str === undefined ? "" : item.str + (item.hasEOL ? " " : "");
        }).join("");
      });
  }

  var _pdfHit = null;           // {page, nth, re}: jumped to, not marked yet

  function showPdfHit() {
    var layer = _pdfHit && pdfBox(_pdfHit.page).querySelector(".mfr-pdf-text[data-ready]");
    if (!layer) return;
    var hit = _pdfHit;
    _pdfHit = null;
    var index = window.MFReaderText.indexText(layer);
    var at = window.MFReaderText.matches(index.text, hit.re, hit.nth + 1)[hit.nth];
    if (!at) return;
    var range = window.MFReaderText.rangeOf(index, at[0], at[1]);
    var host = $id("readerPdf"), stage = host.getBoundingClientRect(), where = range.getBoundingClientRect();
    _suppressScroll = Date.now() + 150;
    host.scrollTop += where.top - stage.top - host.clientHeight / 3;
    if (where.left < stage.left || where.right > stage.right) {
      host.scrollLeft += where.left - stage.left - host.clientWidth / 3;
    }
    var box = layer.parentNode.getBoundingClientRect();
    window.MFReaderText.flash(layer.parentNode, range, box.left, box.top);
  }

  function openPdf(url, startPage, libTried) {
    var seq = _openSeq;
    // pdf.js is loaded on first use, not with every page (window.MF_LIBS in
    // base.html). One attempt; if it fails, the message below says so.
    if (!window.pdfjsLib && !libTried && typeof window.mfLoadLib === "function") {
      setStatus(esc(tr("PDF wird geladen…", "Loading PDF…")));
      var again = function () { if (_open && seq === _openSeq) openPdf(url, startPage, true); };
      window.mfLoadLib("pdf").then(again, again);
      return;
    }
    if (!pdfWorkerReady()) {
      setStatus(esc(tr("Der PDF-Reader konnte nicht geladen werden.",
                       "The PDF reader could not be loaded.")), true);
      return;
    }
    setStatus(esc(tr("PDF wird geladen…", "Loading PDF…")));
    window.pdfjsLib.getDocument({ url: url, isEvalSupported: false }).promise.then(function (doc) {
      // Closed, or another book opened, while the file was downloading: this
      // document must not take over the reader (it used to, and its page
      // number was then saved against the other book).
      if (!_open || seq !== _openSeq) { try { doc.destroy(); } catch (e) {} return; }
      _pdf = doc;
      var host = $id("readerPdf");
      var html = [];
      for (var n = 1; n <= doc.numPages; n++) {
        // One box per page up front, painted on demand: they give the scrollbar
        // its true length immediately, so a 400-page PDF does not grow under
        // the reader's thumb while it renders.
        html.push('<div class="mfr-pdf-page" data-page="' + n + '"></div>');
      }
      host.innerHTML = html.join("");
      host.hidden = false;
      setStatus("");
      // Size first, jump second: the target page has to have its real offset
      // before scrollIntoView is asked to find it.
      doc.getPage(1).then(function (first) {
        if (!_open || seq !== _openSeq) return;
        var size = first.getViewport({ scale: 1 });
        _pdfFirst = [size.width, size.height];
        for (var n = 1; n <= doc.numPages; n++) sizePdfBox(n, pdfBox(n), size);
        applyPdfZoom();
        pdfGoTo(startPage || 1, false);
        host.addEventListener("scroll", onPdfScroll, { passive: true });
        startSaveTimer();
      });
    }).catch(function (err) {
      if (!_open || seq !== _openSeq) return;
      setStatus(esc(tr("PDF konnte nicht geöffnet werden: ", "Could not open the PDF: ") +
                    (err && err.message ? err.message : "?")), true);
    });
  }

  var _pdfScrollTimer = null;
  function onPdfScroll() {
    if (_suppressScroll && Date.now() < _suppressScroll) return;
    if (_pdfScrollTimer) return;
    _pdfScrollTimer = setTimeout(function () {
      _pdfScrollTimer = null;
      var host = $id("readerPdf");
      if (!host || !_pdf) return;
      var pages = host.querySelectorAll(".mfr-pdf-page");
      var mid = host.scrollTop + host.clientHeight / 2;
      for (var i = 0; i < pages.length; i++) {
        if (pages[i].offsetTop + pages[i].offsetHeight >= mid) {
          _pdfPage = i + 1;
          break;
        }
      }
      _percent = (_pdfPage / _pdf.numPages) * 100;
      renderPdfWindow();
      updateProgressUi();
    }, 120);
  }

  // ---- COMIC (CBZ / CBR / CBT / CB7 / CBA) ----------------------------
  // A comic archive is a folder of images with a lid on it. The server does
  // the unpacking and hands out one page per request, so unlike the PDF the
  // reader never holds the document -- only the page on screen and the few it
  // expects to be asked for next. That is the whole reason a 300-page scan is
  // openable at all: 300 canvases up front would be 300 requests and a gigabyte
  // of decoded bitmaps.
  //
  // Page numbers are 0-based inside this section (they are indexes into the
  // archive listing) and 1-based the moment they leave it, because that is what
  // a reader counts and what currentLocation() stores.

  // Below this width a spread is not a spread, it is two half-size pages. The
  // setting is still remembered -- it simply is not applied until there is room.
  var COMIC_SPREAD_MIN_W = 700;
  var COMIC_SWIPE_MIN = 45;     // px of horizontal travel that counts as a turn

  function comicApi(route, path, extra) {
    // The path is a real filesystem path and routinely contains spaces, '&'
    // and '#'; anything less than encodeURIComponent loses half of them.
    return "/api/library/comic/" + route + "?path=" + encodeURIComponent(path) + (extra || "");
  }

  function comicPagesUrl(path) {
    return _online ? "/api/reading-source/pages?url=" + encodeURIComponent(path) : comicApi("pages", path);
  }

  function comicPageUrl(index, path) {
    path = path || _comicPath;
    return _online ? "/api/reading-source/page?url=" + encodeURIComponent(path) + "&n=" + index
      : comicApi("page", path, "&n=" + index);
  }

  // ---- display settings (localStorage only) ----
  // Deliberately not on the reading API and not in the account preferences:
  // "one page or two" is a property of the screen you happen to be holding, the
  // same way the library keeps its grid/list choice locally. The position is
  // the only thing that belongs to the account.

  function comicStore(key) {
    try { return localStorage.getItem("mf-comic-" + key); } catch (e) { return null; }
  }
  function comicSave(key, value) {
    try { localStorage.setItem("mf-comic-" + key, String(value)); } catch (e) { /* private mode */ }
  }

  function loadComicPrefs() {
    var stored = comicStore("spread");       // "0" | "1" | "strip"
    var dir = comicStore("dir");
    var fit = comicStore("fit");
    var theme = comicStore("theme");
    var wide = window.innerWidth >= COMIC_SPREAD_MIN_W && window.innerWidth > window.innerHeight;
    _comicPrefs = {
      // Nothing stored yet: a wide landscape window gets the spread the pages
      // were drawn as, a phone gets the single page it has room for.
      mode: stored === "strip" ? "strip"
        : (stored === null ? wide : stored === "1") ? "double" : "single",
      cover: comicStore("cover") === "paired" ? "paired" : "alone",
      // Same idea for the fit. On a phone, filling the width and scrolling down
      // the page is how a comic is actually read; on a desktop the whole page
      // fits at once and turning it beats scrolling it.
      fit: (fit === "width" || fit === "height" || fit === "native")
        ? fit
        : (window.innerWidth < COMIC_SPREAD_MIN_W ? "width" : "height"),
      zoom: comicStore("zoom") || "100",
      dir: dir === "ltr" || dir === "rtl" ? dir : "auto",
      // Dark until chosen otherwise, whatever paper the books are read on.
      theme: PALETTES[theme] ? theme : "dark",
      strip: parseInt(comicStore("strip-width"), 10) || 0,      // px, 0 = see stripWidth()
      pace: parseInt(comicStore("pace"), 10) || 3               // of the auto-scroll, 1..9
    };
  }

  /** "single" | "double" | "strip" for the file on screen. */
  function comicMode() {
    return _comicStrip ? (_comicPick || "strip") : _comicPrefs.mode;
  }

  function comicStripOn() { return _kind === "comic" && comicMode() === "strip"; }

  /** Turned right to left? A strip runs downwards and has no such direction. */
  function comicRtl() {
    if (_kind !== "comic" || comicStripOn()) return false;
    return _comicPrefs.dir === "auto" ? _comicRtl : _comicPrefs.dir === "rtl";
  }

  function comicSpreadOn() {
    return comicMode() === "double" && window.innerWidth >= COMIC_SPREAD_MIN_W;
  }

  /** Wider than high: a drawing across two pages that was scanned as one. */
  function comicWide(index) {
    var size = _comicSizes[index];
    return !!size && size[0] > size[1];
  }

  /** Index of the lower page of the spread that `index` belongs to. */
  function comicSpreadStart(index) {
    if (!comicSpreadOn()) return index;
    // The cover stands on its own, so the pairs start on the odd indexes:
    // [0] [1,2] [3,4] ... which is how the printed book falls open, and why
    // it is the default. It is a setting all the same, because scanners are
    // inconsistent about whether page 1 is the cover or the first story page,
    // and a half-page offset ruins every double spread in the book. For the
    // same reason a page that is a spread already stands alone, and the pairs
    // start again behind it.
    var start = 0, after = 0;
    while (after <= index) {
      start = after;
      after += (start === 0 && _comicPrefs.cover === "alone") || comicWide(start) || comicWide(start + 1) ? 1 : 2;
    }
    return start;
  }

  /** How many pages the spread starting at `start` actually shows: 1 or 2. */
  function comicSpreadSpan(start) {
    return comicSpreadOn() && start + 1 < _comicCount && comicSpreadStart(start + 1) === start ? 2 : 1;
  }

  function comicPageLabel() {
    // A strip is cut into pieces of any size, their number means nothing.
    if (comicStripOn()) return Math.round(_percent) + "%";
    var left = _comicPage + 1;
    return (comicSpreadSpan(_comicPage) > 1 ? left + "–" + (left + 1) : String(left)) + " / " + _comicCount;
  }

  // ---- lazy loading ----

  // Aborts a request still running: slow pages nobody waits for any more would
  // otherwise hold the browser's few connections and stall the page on screen.
  function dropPreload(key) {
    _comicPreload[key].src = "";
    delete _comicPreload[key];
  }

  function preloadComic(from) {
    var i;
    for (i = from; i < from + COMIC_PRELOAD && i < _comicCount; i++) {
      if (_comicPreload[i]) continue;
      var img = new Image();
      img.decoding = "async";
      img.onload = learnSize.bind(null, i, img);
      img.src = comicPageUrl(i);
      _comicPreload[i] = img;
    }
    // Let go of everything outside the window. An Image the page still refers
    // to is a decoded bitmap in memory, and reading a long comic front to back
    // would otherwise end with all of it resident at once.
    var keepFrom = _comicPage - 2;
    var keepTo = from + COMIC_PRELOAD;
    Object.keys(_comicPreload).forEach(function (key) {
      var n = parseInt(key, 10);
      if (n < keepFrom || n > keepTo) dropPreload(key);
    });
  }

  // ---- layout ----
  // Sized in JS rather than in CSS, unlike the PDF's page boxes: the
  // answer depends on the page's own aspect ratio. The server tells it for
  // most files; otherwise only the browser knows it, and only once the image
  // has arrived, so every img calls back in here on load.

  /** Notes the size of a page that has arrived. True if that is news. */
  function learnSize(index, img) {
    var size = _comicSizes[index];
    if (!img.naturalWidth || (size && size[0] === img.naturalWidth && size[1] === img.naturalHeight)) return false;
    _comicSizes[index] = [img.naturalWidth, img.naturalHeight];
    return true;
  }

  function layoutComic() {
    var host = $id("readerComic");
    if (!host || host.hidden) return;
    if (comicStripOn()) { sizeStrip(); loadStripPages(); return; }
    var imgs = host.querySelectorAll(".mfr-comic-img");
    if (!imgs.length) return;
    var zoom = Math.max(0.25, (parseInt(_comicPrefs.zoom, 10) || 100) / 100);
    var boxW = Math.max(80, host.clientWidth / imgs.length);
    var boxH = Math.max(80, host.clientHeight);
    Array.prototype.forEach.call(imgs, function (img) {
      var size = _comicSizes[img.getAttribute("data-page")];
      if (!size) {
        // Nothing to scale yet. Leaving the box empty rather than guessing
        // stops the page from jumping once the real size arrives.
        img.style.width = ""; img.style.height = "";
        return;
      }
      var ratio = size[0] / size[1];
      var width;
      if (_comicPrefs.fit === "native") width = size[0];
      else if (_comicPrefs.fit === "width") width = boxW;
      else width = Math.min(boxW, boxH * ratio);   // whole page, both edges inside
      width *= zoom;
      img.style.width = Math.round(width) + "px";
      img.style.height = Math.round(width / ratio) + "px";
    });
  }

  var _resizeTimer = null;
  /** The stage got another size: the window did, or the side panel moved it. */
  function onResize() {
    if (!_open) return;
    _anchorHeld = true;
    if (_resizeTimer) clearTimeout(_resizeTimer);
    _resizeTimer = setTimeout(function () {
      _resizeTimer = null;
      if (_kind === "epub") { layoutEpub(); applyModeVisibility(); syncSheet(); return; }
      if (_kind === "pdf") { applyPdfZoom(); return; }
      // Laid out in place: going to the page would jump back to its top.
      if (comicStripOn()) { layoutComic(); syncSheet(); return; }
      // Turning a phone can switch the spread on or off, and that changes WHICH
      // pages are on screen -- so this goes through comicGoTo rather than
      // renderComic: the page count on the footer has to follow the change.
      comicGoTo(_comicPage);
    }, 150);
  }

  // ---- rendering ----

  function onComicImgLoad() {
    this.classList.remove("is-broken");
    this.classList.add("is-ready");
    this.alt = "";
    learnSize(this.getAttribute("data-page"), this);
    // It turned out to be a spread of its own: not next to another page then.
    if (comicSpreadStart(_comicPage) !== _comicPage ||
        comicSpreadSpan(_comicPage) !== this.parentNode.children.length) comicGoTo(_comicPage);
    layoutComic();
    comicToSide();
  }
  function onComicImgError() {
    this.classList.remove("is-ready");
    this.classList.add("is-broken");
    this.alt = comicBrokenText(+this.getAttribute("data-page"));
  }
  function comicBrokenText(n) {
    return tr("Seite " + (n + 1) + " konnte nicht geladen werden. Klicke hier, um es noch einmal zu versuchen.",
              "Page " + (n + 1) + " could not be loaded. Click here to try again.");
  }

  /** A page wider than the screen starts at the side it is read from. */
  function comicToSide() {
    var host = $id("readerComic");
    if (host) host.scrollLeft = comicRtl() ? host.scrollWidth : 0;
  }

  // ---- strip: every page below the last, in one scroll area ----
  // Each page is a box that keeps its height while its image comes and goes, so
  // only the pages around the viewport are ever loaded. Below the last one lies
  // a card that leads on to the next chapter.

  var STRIP_W = 800;            // at least this wide, where the window allows it
  var _stripDrawn = 0;          // width the strip was drawn in, 0 = not known
  var _stripInto = 0;           // how far into _comicPage the top edge is, 0..1
  var _stripGoal = null;        // {page, into} gone to; holds until the reader scrolls
  var _stripTop = 0;            // where that put the scroll area
  var _stripFrame = 0;
  var _endTimer = null;

  function stripEl() {
    var host = $id("readerComic");
    return host && host.querySelector(".mfr-comic-strip");
  }

  /** As wide as set by hand, else as wide as it was drawn, within reason. */
  function stripWidth() {
    var room = $id("readerComic").clientWidth;
    if (_comicPrefs.strip) return Math.min(room, _comicPrefs.strip);
    var width = Math.max(STRIP_W, Math.min(_stripDrawn, room * 0.6));
    return width > room * 0.9 ? room : width;      // no thin margins on a tablet
  }

  function stripPercent() { return Math.round(stripWidth() / $id("readerComic").clientWidth * 100); }

  /** How far the scroll area goes until the last page ends at the lower edge. */
  function stripReach(host, strip) {
    return Math.max(0, strip.offsetTop + strip.offsetHeight - host.clientHeight);
  }

  /** What is at a height (px from the top edge) of the viewport: {page, into}.
   *  Pages whose size is not known still change their height while they load:
   *  until somebody scrolls, the place gone to is the place at the top. */
  function stripPlace(host, strip, below) {
    if (!below) {
      if (_stripGoal && Math.abs(host.scrollTop - _stripTop) <= 1) return _stripGoal;
      _stripGoal = null;
    }
    var at = host.scrollTop + (below || 0), boxes = strip.children, i = 0;
    while (i < boxes.length - 1 && boxes[i].offsetTop + boxes[i].offsetHeight <= at + 1) i++;
    return { page: i, into: Math.min(0.99, (at - boxes[i].offsetTop) / (boxes[i].offsetHeight || 1)) };
  }

  /** Put a place at the top edge and keep it there until the reader scrolls.
   *  The very beginning lies below the header, and the end is the last page. */
  function holdStrip(host, strip, place) {
    var page = strip.children[place.page];
    var want = place.page || place.into
      ? Math.min(stripReach(host, strip), page.offsetTop + place.into * page.offsetHeight) : 0;
    // Only when it moved: writing scrollTop stops a running touch scroll.
    if (Math.abs(want - host.scrollTop) > 1) host.scrollTop = want;
    _stripGoal = place;
    _stripTop = host.scrollTop;
  }

  function renderStrip() {
    var host = $id("readerComic");
    if (!host || !_comicCount) return;
    var strip = stripEl();
    if (!strip) {
      host.innerHTML = "";
      strip = document.createElement("div");
      strip.className = "mfr-comic-strip";
      for (var i = 0; i < _comicCount; i++) {
        var box = document.createElement("div");
        box.className = "mfr-strip-page";
        strip.appendChild(box);
      }
      host.appendChild(strip);
      renderStripEnd();
      _stripGoal = null;
      sizeStrip();
    }
    holdStrip(host, strip, { page: _comicPage, into: _stripInto });
    loadStripPages();
  }

  /** What comes after the last page. */
  function renderStripEnd() {
    var host = $id("readerComic");
    if (!stripEl()) return;
    var end = host.querySelector(".mfr-strip-end");
    if (!end) {
      end = document.createElement("div");
      host.appendChild(end);
    }
    var to = chapterAt("next");
    end.className = "mfr-strip-end" + (to ? " has-next" : "");
    end.innerHTML = "<p>" + esc(tr("Ende von ", "End of ") + _title) + "</p>" + (to
      ? '<button type="button" class="mfr-btn mfr-btn--main">' + esc(tr("Weiter mit ", "Continue with ") + to.title) +
        "</button><p>" + esc(tr("Oder einfach weiterscrollen", "Or just scroll on")) + "</p>"
      : hasChapters() ? "<p>" + esc(lastChapterText()) + "</p>" : "");
    if (to) end.querySelector("button").addEventListener("click", function () { openChapter("next"); });
  }

  /** At the very bottom the next chapter opens by itself, after a moment in
   *  which scrolling back still prevents it. */
  function stripAtEnd(host) {
    var there = host.scrollTop + host.clientHeight >= host.scrollHeight - 2 && !!chapterAt("next");
    if (there === !!_endTimer) return;
    host.querySelector(".mfr-strip-end").classList.toggle("is-due", there);
    clearTimeout(_endTimer);
    _endTimer = there ? setTimeout(function () { openChapter("next"); }, 800) : null;
  }

  /** Size every box and keep what is at the top of the viewport there. */
  function sizeStrip() {
    var host = $id("readerComic");
    var strip = stripEl();
    if (!strip) return;
    var place = stripPlace(host, strip);
    var width = stripWidth();
    var known = _comicSizes.find(Boolean) || [1, 1.4];
    Array.prototype.forEach.call(strip.children, function (box, n) {
      var size = _comicSizes[n] || known;
      box.style.width = Math.round(width) + "px";
      box.style.height = Math.round(width * size[1] / size[0]) + "px";
    });
    if (place === _stripGoal) { holdStrip(host, strip, place); return; }
    var page = strip.children[place.page], want = page.offsetTop + place.into * page.offsetHeight;
    if (Math.abs(want - host.scrollTop) > 1) host.scrollTop = want;
  }

  function loadStripPages() {
    var host = $id("readerComic");
    var strip = stripEl();
    if (!strip) return;
    var view = host.clientHeight;
    Array.prototype.forEach.call(strip.children, function (box, n) {
      var above = host.scrollTop - box.offsetTop - box.offsetHeight;
      var below = box.offsetTop - host.scrollTop - view;
      if (above < view && below < view * 3) {
        if (!box.firstChild) loadStripPage(box, n);
      } else if ((above > view * 5 || below > view * 7) && box.firstChild) {
        box.firstChild.removeAttribute("src");   // aborts a request still running
        box.innerHTML = "";
      }
    });
  }

  function loadStripPage(box, n) {
    var img = document.createElement("img");
    img.alt = "";
    img.decoding = "async";
    img.addEventListener("load", function () {
      if (img.parentNode !== box || !learnSize(n, img)) return;
      // Where the server does not know, the first picture says how wide it is.
      if (_comicStrip && !_stripDrawn) _stripDrawn = img.naturalWidth;
      sizeStrip();
      loadStripPages();
      comicProgress();
    });
    img.addEventListener("error", function () {
      box.classList.add("is-broken");
      img.alt = comicBrokenText(n);
    });
    box.classList.remove("is-broken");
    img.src = comicPageUrl(n);
    box.appendChild(img);
  }

  function onStripScroll() {
    if (_stripFrame || !stripEl()) return;
    _stripFrame = requestAnimationFrame(function () {
      _stripFrame = 0;
      var host = $id("readerComic");
      var strip = stripEl();
      if (!strip || !_comicCount) return;
      loadStripPages();
      stripAtEnd(host);
      var place = stripPlace(host, strip);
      if (place === _stripGoal) return;
      _comicPage = place.page;
      _stripInto = Math.max(0, place.into);
      comicProgress();
    });
  }

  // ---- scrolling by key ----

  var _glide = null;            // where a smooth scroll that is still under way ends
  var _glideTimer = null;

  /** Scroll the comic by so many pixels. Keys pressed faster than it moves add up. */
  function glide(by) {
    var host = $id("readerComic");
    var from = _glide === null ? host.scrollTop : _glide;
    _glide = Math.max(0, Math.min(host.scrollHeight - host.clientHeight, from + by));
    host.scrollTo({ top: _glide, behavior:
      window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    clearTimeout(_glideTimer);
    _glideTimer = setTimeout(endGlide, 600);
    restAuto();
  }

  function endGlide() { clearTimeout(_glideTimer); _glide = null; }

  /** Scroll by almost a screen; false when there is nothing left that way. */
  function stepScreen(dir) {
    var host = $id("readerComic");
    var end = host.scrollHeight - host.clientHeight;
    if (dir > 0 ? host.scrollTop >= end - 2 : host.scrollTop <= 2) return false;
    glide(dir * host.clientHeight * 0.9);
    return true;
  }

  // ---- auto-scroll: a strip that moves by itself ----

  var PACE = 0.05;              // widths of the strip per second, times 1..9
  var _auto = null;             // {at, last, rest, frame} while it runs
  var _rolling = false;         // it ran when the chapter before was over

  function setAuto(on) {
    if (_auto) {
      cancelAnimationFrame(_auto.frame);
      if (_auto.lock) _auto.lock.release().catch(function () {});
      _auto = null;
    }
    if (on && comicStripOn() && _comicCount) {
      var run = _auto = { at: 0, last: performance.now(), rest: 0 };
      run.frame = requestAnimationFrame(autoStep);
      // Nobody touches the screen meanwhile, which would turn it off. Browsers
      // only allow this over https.
      if (navigator.wakeLock) {
        navigator.wakeLock.request("screen").then(function (lock) {
          if (_auto === run) run.lock = lock; else lock.release();
        }).catch(function () {});
      }
      hideChrome();
    }
    $id("readerAuto").classList.toggle("is-running", !!_auto);
    $id("readerAuto").setAttribute("aria-pressed", _auto ? "true" : "false");
  }

  function toggleAuto() { setAuto(!_auto); }

  /** The reader scrolls: out of the way for a moment. */
  function restAuto() { if (_auto) _auto.rest = performance.now() + 700; }

  function autoStep(now) {
    var host = $id("readerComic"), strip = stripEl();
    if (!strip) { setAuto(false); return; }
    var passed = Math.min(100, now - _auto.last);
    _auto.last = now;
    if (now > _auto.rest) {
      if (Math.abs(host.scrollTop - _auto.at) > 2) _auto.at = host.scrollTop;   // somebody scrolled
      _auto.at += strip.firstChild.offsetWidth * PACE * _comicPrefs.pace * passed / 1000;
      host.scrollTop = _auto.at;
      // The last picture has gone up half the screen by then.
      if (host.scrollTop > stripReach(host, strip) + host.clientHeight / 2 ||
          host.scrollTop + host.clientHeight >= host.scrollHeight - 2) {
        if (chapterAt("next")) openChapter("next"); else { setAuto(false); wakeChrome(); }
        return;
      }
    }
    _auto.frame = requestAnimationFrame(autoStep);
  }

  function renderComic() {
    if (comicStripOn()) { renderStrip(); return; }
    var host = $id("readerComic");
    if (!host || !_comicCount) return;
    var view = host.querySelector(".mfr-comic-view");
    if (!view) {
      host.innerHTML = "";       // the strip, when the layout was just switched
      view = document.createElement("div");
      view.className = "mfr-comic-view";
      host.appendChild(view);
    }
    _comicPage = comicSpreadStart(_comicPage);
    var span = comicSpreadSpan(_comicPage);
    view.classList.toggle("is-rtl", comicRtl());

    // The <img> elements are reused instead of rebuilt: a fresh element starts
    // a fresh request even when the bytes are already cached, and that is
    // exactly what makes a page turn flash empty.
    var imgs = Array.prototype.slice.call(view.querySelectorAll(".mfr-comic-img"));
    while (imgs.length > span) {
      var gone = imgs.pop();
      if (gone.parentNode) gone.parentNode.removeChild(gone);
    }
    while (imgs.length < span) {
      var img = document.createElement("img");
      img.className = "mfr-comic-img";
      img.alt = "";
      img.decoding = "async";
      img.addEventListener("load", onComicImgLoad);
      img.addEventListener("error", onComicImgError);
      view.appendChild(img);
      imgs.push(img);
    }
    for (var i = 0; i < span; i++) {
      var n = _comicPage + i;
      var url = comicPageUrl(n);
      if (imgs[i].getAttribute("data-src") === url) continue;
      imgs[i].classList.remove("is-ready");
      imgs[i].classList.remove("is-broken");
      imgs[i].setAttribute("data-src", url);
      imgs[i].setAttribute("data-page", String(n));
      imgs[i].src = url;
    }
    host.scrollTop = 0;
    layoutComic();
    comicToSide();
    preloadComic(_comicPage + span);
  }

  // ---- navigation ----

  /** Go to a page; in a strip 3.5 is the middle of the fourth. */
  function comicGoTo(index) {
    if (!_comicCount) return;
    index = Math.max(0, Math.min(_comicCount - 0.01, index));
    _comicPage = comicSpreadStart(Math.floor(index));
    _stripInto = comicStripOn() ? index % 1 : 0;
    renderComic();
    comicProgress();
  }

  /** Go to a part (0..1) of the comic. */
  function comicGoToPart(part) {
    var host = $id("readerComic"), strip = stripEl();
    if (!strip) { comicGoTo(Math.round(part * (_comicCount - 1))); return; }
    // Stays the end, too, while the pages above it still get their height.
    if (part === 1) { comicGoTo(_comicCount - 0.01); return; }
    host.scrollTop = part * stripReach(host, strip);
    var place = stripPlace(host, strip);
    comicGoTo(place.page + Math.max(0, place.into));
  }

  function comicProgress() {
    var host = $id("readerComic"), strip = stripEl();
    if (strip) {
      var reach = stripReach(host, strip);
      _percent = reach ? Math.min(100, host.scrollTop / reach * 100) : 100;
    } else {
      _percent = (_comicPage + comicSpreadSpan(_comicPage)) / _comicCount * 100;
    }
    updateProgressUi();
    if (_percent > 80) warmNextChapter();
  }

  function comicNext() {
    if (!_comicCount) { wakeChrome(); return; }
    if (comicStripOn()) { if (!stepScreen(1)) openChapter("next"); return; }
    var span = comicSpreadSpan(_comicPage);
    if (_comicPage + span >= _comicCount) { openChapter("next"); return; }
    comicGoTo(_comicPage + span);
  }

  function comicPrev() {
    if (!_comicCount) { wakeChrome(); return; }
    if (comicStripOn()) { if (!stepScreen(-1)) openChapter("prev"); return; }
    if (_comicPage <= 0) { openChapter("prev"); return; }
    comicGoTo(_comicPage - 1);
  }

  /** Space and PageDown: to the end of a page that is higher than the screen
   *  before they turn it. */
  function stepComic(dir) {
    if (!comicStripOn() && stepScreen(dir)) return;
    if (dir > 0) comicNext(); else comicPrev();
  }

  // ---- next and previous chapter ----

  function chapterAt(dir) {
    var here = _chapters.indexOf(chapterHere());
    var near = _onlineNear[dir];
    return (here >= 0 && _chapters[here + (dir === "next" ? 1 : -1)]) ||
      (near ? { path: near.url, ext: "online", title: near.title, key: near.url } : null);
  }

  function chapterHere() { return _chapters.find(function (c) { return c.path === _path; }); }

  function hasChapters() { return _online || _chapters.length > 1; }

  function lastChapterText() { return tr("Das war das letzte Kapitel.", "That was the last chapter."); }

  function openChapter(dir) {
    var to = chapterAt(dir);
    if (!to) {
      if (dir === "next" && hasChapters()) showNote(lastChapterText());
      return;
    }
    goToChapter(to, dir);
    showNote((dir === "next" ? tr("Weiter mit: ", "Continuing with: ")
                             : tr("Zurück zu: ", "Back to: ")) + (to.title || to.path));
  }

  function goToChapter(to, how) {
    savePosition();
    // Beside the page the list stays, over the page it has done its work.
    var listed = panelDocked() && !$id("readerToc").hidden;
    openBook(to.path, to.ext, to.title, to.key, _chapters, how);
    if (listed) toggleToc(true);
  }

  var _warm = null;             // {path, images}: the chapter that comes next

  /** The end is near: have the next chapter at hand by then. */
  function warmNextChapter() {
    var to = chapterAt("next");
    if (!to || to.ext === "pdf" || (_warm && _warm.path === to.path)) return;
    var warm = _warm = { path: to.path, images: [] };
    fetch(comicPagesUrl(to.path)).then(function (r) { return r.json(); }).then(function (res) {
      for (var i = 0; res.ok && i < Math.min(3, res.count) && _warm === warm; i++) {
        warm.images[i] = new Image();
        warm.images[i].src = comicPageUrl(i, to.path);
      }
    }).catch(function () { /* it loads when it is opened */ });
  }

  /** The series of the file, where whoever opened it did not name it. */
  function loadChapters() {
    var seq = _openSeq;
    fetch(comicApi("chapters", _path)).then(function (r) { return r.json(); }).then(function (res) {
      if (!_open || seq !== _openSeq) return;
      _chapters = res.chapters || [];
      applyModeVisibility();
      if (_kind === "comic") renderStripEnd();
      if (!$id("readerToc").hidden) showTab(_tab);
    }).catch(function () { /* reading goes on without */ });
  }

  // ---- the list of chapters in the side panel ----

  var CHAPTERS_PER_PAGE = 20;

  function renderChapterList(page) {
    var host = $id("readerChapters");
    var here = _chapters.indexOf(chapterHere());
    var last = Math.ceil(_chapters.length / CHAPTERS_PER_PAGE) - 1;
    page = Math.max(0, Math.min(last, page === undefined ? Math.floor(here / CHAPTERS_PER_PAGE) : page));
    var from = page * CHAPTERS_PER_PAGE;
    var shown = _chapters.slice(from, from + CHAPTERS_PER_PAGE);
    host.innerHTML = shown.map(function (c, i) {
      return '<button type="button" class="mfr-toc-item mfr-toc-chapter' + (from + i === here ? " is-current" : "") +
        '" data-chapter="' + (from + i) + '"><span>' + esc(c.label || c.title) + "</span><span data-read></span></button>";
    }).join("") + (last ? '<div class="mfr-pager">' +
      '<button type="button" class="mfr-btn" data-page="' + (page - 1) + '"' + (page ? "" : " disabled") +
        ' aria-label="' + esc(tr("Vorherige Kapitel", "Previous chapters")) + '">‹</button><span>' +
      (from + 1) + "–" + (from + shown.length) + " " + esc(tr("von", "of")) + " " + _chapters.length + "</span>" +
      '<button type="button" class="mfr-btn" data-page="' + (page + 1) + '"' + (page < last ? "" : " disabled") +
        ' aria-label="' + esc(tr("Weitere Kapitel", "More chapters")) + '">›</button></div>' : "");
    // What has been read of them.
    fetch("/api/reading/bulk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ books: shown.map(function (c) { return c.key; }) })
    }).then(function (r) { return r.json(); }).then(function (read) {
      Array.prototype.forEach.call(host.querySelectorAll("[data-chapter]"), function (btn) {
        var chapter = _chapters[btn.getAttribute("data-chapter")], at = chapter && read[chapter.key];
        if (at && at.percent >= 1) {
          btn.lastChild.textContent = at.finished ? tr("gelesen", "read") : Math.round(at.percent) + "%";
        }
      });
    }).catch(function () { /* the list works without */ });
  }

  function onChapterListClick(ev) {
    var btn = ev.target.closest("button");
    if (!btn || _kind === "epub") return;
    if (btn.hasAttribute("data-page")) { renderChapterList(+btn.getAttribute("data-page")); return; }
    var to = _chapters[btn.getAttribute("data-chapter")];
    if (!to) return;
    if (to.path === _path) leavePanel(); else goToChapter(to, "pick");
  }

  // The app's toast element. showToast() itself is not loaded on every page
  // that can open the reader.
  var _noteTimer = null;
  function showNote(text) {
    var el = $id("toast");
    if (!el) return;
    el.textContent = text;
    el.style.display = "";
    el.classList.add("show");
    clearTimeout(_noteTimer);
    _noteTimer = setTimeout(function () { el.classList.remove("show"); }, 3000);
  }

  /** 1-based page to open at. A comic that was read to its end starts over,
   *  unless somebody goes back to it from the next one; so does any other
   *  chapter that is entered by reading on. "Finished" begins before the end:
   *  of 300 pages the last six are still to be read then. */
  function startPageFrom(pos) {
    var over = _entered === "next" ? pos.finished : pos.percent >= 99.9;
    if (over && _entered !== "prev" && (_kind === "comic" || _entered)) return 1;
    return parseFloat(pos.location) || 1;
  }

  // ---- pointer and touch ----

  var _comicTouch = null;
  var _comicTouchAt = 0;        // when a finger was last on the page
  var _comicSwipeAt = 0;
  var _mouse = "";              // where the pointer was last
  var _stillTimer = null;

  /** The mouse brings the bars at the upper and lower edge only, and is itself
   *  gone when it rests. */
  function onComicPointer(ev) {
    if (_kind !== "comic" || ev.pointerType !== "mouse") return;
    // Browsers also report a move when the page moves under a resting pointer.
    var at = ev.clientX + "," + ev.clientY;
    if (at === _mouse) return;
    _mouse = at;
    var shell = $id("readerShell"), box = shell.getBoundingClientRect();
    shell.classList.remove("is-still");
    clearTimeout(_stillTimer);
    _stillTimer = setTimeout(function () { shell.classList.add("is-still"); }, IDLE_MS);
    // At the right edge it is on its way to the scrollbar.
    if (ev.clientX < box.right - 20 && (ev.clientY < box.top + 70 || ev.clientY > box.bottom - 70)) wakeChrome();
  }

  function onComicClick(ev) {
    if (!_comicCount) return;
    // A swipe ends in a click on most touch browsers; turning the page twice
    // for one gesture is the classic version of this bug.
    if (Date.now() - _comicSwipeAt < 500 || ev.target.closest("button")) return;
    // It closes what is open over the page, see bindOnce().
    if (!$id("readerSheet").hidden || (!$id("readerToc").hidden && !panelDocked())) return;
    var broken = ev.target.closest(".is-broken");
    if (broken) { retryComicPage(broken); wakeChrome(); return; }
    if (_auto) { setAuto(false); wakeChrome(); return; }
    var rect = this.getBoundingClientRect();
    var part = (ev.clientX - rect.left) / rect.width;
    // A finger has no other way to call the bars than the middle of the page.
    var middle = Date.now() - _comicTouchAt < 1000 && part > 0.33 && part < 0.67;
    if (comicStripOn() || middle) {
      if ($id("readerShell").classList.contains("is-idle")) wakeChrome(); else hideChrome();
    } else if (part < 0.5) goLeft();
    else goRight();
  }

  function retryComicPage(broken) {
    if (comicStripOn()) {
      broken.innerHTML = "";
      loadStripPage(broken, Array.prototype.indexOf.call(broken.parentNode.children, broken));
    } else {
      broken.removeAttribute("data-src");
      renderComic();
    }
  }

  function onComicTouchStart(ev) {
    _comicTouchAt = Date.now();
    if (ev.touches.length !== 1) { _comicTouch = null; return; }
    _comicTouch = { x: ev.touches[0].clientX, y: ev.touches[0].clientY };
  }

  function onComicTouchMove(ev) {
    endGlide();
    restAuto();
    // Fingers tremble; a tap is about to call the bars or send them away itself.
    var start = _comicTouch, now = ev.touches[0];
    if (start && Math.hypot(now.clientX - start.x, now.clientY - start.y) > 12) hideChrome();
  }

  function onComicTouchEnd(ev) {
    var start = _comicTouch;
    _comicTouch = null;
    _comicTouchAt = Date.now();
    if (!start || comicStripOn()) return;
    var touch = ev.changedTouches && ev.changedTouches[0];
    if (!touch) return;
    var dx = touch.clientX - start.x;
    var dy = touch.clientY - start.y;
    // Horizontal, and clearly so. A diagonal drag on a page zoomed past the
    // screen is panning; turning the page out from under that finger is worse
    // than asking for a second, straighter swipe.
    if (Math.abs(dx) < COMIC_SWIPE_MIN || Math.abs(dx) < Math.abs(dy) * 1.4) return;
    _comicSwipeAt = Date.now();
    if ((dx < 0) !== comicRtl()) comicNext(); else comicPrev();
  }

  var _wheel = { sum: 0, at: 0, until: 0 };

  /** -1 or 1 once the wheel has moved by about a notch, else 0; then nothing
   *  for *pause* ms, or one flick on a touchpad would count as ten. */
  function wheelStep(ev, pause) {
    var now = Date.now();
    if (now < _wheel.until) return 0;
    if (now - _wheel.at > 400) _wheel.sum = 0;
    _wheel.at = now;
    _wheel.sum += ev.deltaMode ? ev.deltaY * 33 : ev.deltaY;
    if (Math.abs(_wheel.sum) < 50) return 0;
    _wheel.until = now + pause;
    var step = _wheel.sum > 0 ? 1 : -1;
    _wheel.sum = 0;
    return step;
  }

  function onComicWheel(ev) {
    if (ev.ctrlKey || ev.metaKey) {
      ev.preventDefault();
      var zoom = wheelStep(ev, 60);
      if (zoom) setComicZoom(zoom * -10);
      return;
    }
    endGlide();
    restAuto();
    hideChrome();
    // A strip and a page that is higher than the screen are scrolled by it.
    if (comicStripOn() || this.scrollHeight > this.clientHeight + 2) return;
    var step = wheelStep(ev, 250);
    if (step) { if (step > 0) comicNext(); else comicPrev(); }
  }

  // ---- settings ----

  function setComicSpread(mode) {
    if (mode === comicMode()) return;
    if (_comicStrip) {
      _comicPick = mode;         // about this title only, so it is not stored
    } else {
      _comicPrefs.mode = mode;
      comicSave("spread", mode === "strip" ? "strip" : mode === "double" ? "1" : "0");
    }
    setAuto(false);
    applyModeVisibility();
    comicGoTo(_comicPage);
    syncSheet();
  }

  function setComicDir(dir) {
    _comicPrefs.dir = dir;
    comicSave("dir", dir);
    applyModeVisibility();
    syncSheet();
    comicGoTo(_comicPage);
  }

  function setComicCover(mode) {
    _comicPrefs.cover = mode === "paired" ? "paired" : "alone";
    comicSave("cover", _comicPrefs.cover);
    syncSheet();
    comicGoTo(_comicPage);
  }

  function setComicFit(fit) {
    if (fit !== "width" && fit !== "height" && fit !== "native") return;
    _comicPrefs.fit = fit;
    comicSave("fit", fit);
    syncSheet();
    $id("readerComic").scrollTop = 0;
    layoutComic();
    comicToSide();
  }

  /** *delta* is "reset" or a number whose sign says in which direction. */
  function setComicZoom(delta) {
    wakeChrome();
    if (comicStripOn()) { setStripWidth(delta); return; }
    var zoom = delta === "reset"
      ? 100
      : Math.max(25, Math.min(400, (parseInt(_comicPrefs.zoom, 10) || 100) + delta));
    _comicPrefs.zoom = String(zoom);
    comicSave("zoom", zoom);
    syncSheet();
    layoutComic();
  }

  /** In steps of a twentieth of the window, but kept in pixels: a strip should
   *  not get smaller because the window does. */
  function setStripWidth(delta) {
    var percent = Math.round(stripPercent() / 5) * 5 + (delta > 0 ? 5 : -5);
    _comicPrefs.strip = delta === "reset" ? 0
      : percent >= 100 ? 9999
      : Math.round($id("readerComic").clientWidth * Math.max(20, percent) / 100);
    comicSave("strip-width", _comicPrefs.strip);
    syncSheet();
    layoutComic();
  }

  function setPace(delta) {
    _comicPrefs.pace = Math.max(1, Math.min(9, _comicPrefs.pace + delta));
    comicSave("pace", _comicPrefs.pace);
    syncSheet();
  }

  // ---- opening ----

  /** *pos*: the stored position, as loadPosition() has it. */
  function openComic(path, pos) {
    // Same guard as openPdf: a listing that arrives after another comic was
    // opened must not take over (and get its page saved against that one).
    var seq = _openSeq;
    _comicPath = path;
    setStatus('<div class="mfr-spinner"></div>' +
              esc(_online ? tr("Kapitel wird geladen…", "Loading chapter…")
                          : tr("Comic wird geöffnet…", "Opening comic…")));
    fetch(comicPagesUrl(path))
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!_open || _kind !== "comic" || seq !== _openSeq) return;
        if (_online && !(res && res.ok && res.count > 0)) {
          showOnlineError(path, pos, res && res.error);
          return;
        }
        if (!res || !res.ok || res.readable === false) {
          showComicBlocked(path, res || {});
          return;
        }
        _comicCount = parseInt(res.count, 10) || 0;
        if (!_comicCount) { showComicBlocked(path, { reason: "unreadable" }); return; }
        _comicRtl = !!res.rtl;
        _comicStrip = !!res.strip;
        _comicSizes = res.sizes || [];
        // The one in the middle: the first and the last are often credits.
        var widths = _comicSizes.filter(Boolean).map(function (size) { return size[0]; })
          .sort(function (a, b) { return a - b; });
        _stripDrawn = _comicStrip && widths.length ? widths[widths.length >> 1] : 0;
        if (_online) {
          _onlineNear = { next: res.next, prev: res.prev };
          if (!_title && res.title) setTitle(res.title);
        }
        var host = $id("readerComic");
        if (host) host.hidden = false;
        applyModeVisibility();
        syncSheet();
        setStatus("");
        comicGoTo(Math.max(0, startPageFrom(pos) - 1));
        startSaveTimer();
        // Just looking in does not make it unread again, turning a page does.
        if (pos.finished) _lastSaved = { body: positionBody(), done: true };
        if (_rolling) setAuto(true);
      })
      .catch(function () {
        if (!_open || _kind !== "comic" || seq !== _openSeq) return;
        if (_online) showOnlineError(path, pos, "");
        else showComicBlocked(path, { reason: "network" });
      });
  }

  /** The source did not deliver the chapter; its next answer may be different. */
  function showOnlineError(path, pos, text) {
    wakeChrome();
    setStatus(
      esc(text || tr("Das Kapitel konnte nicht geladen werden.",
                     "The chapter could not be loaded.")) +
      ' <button type="button" class="mfr-btn" id="readerComicRetry">' +
      esc(tr("Erneut versuchen", "Try again")) + "</button>", true);
    $id("readerComicRetry").addEventListener("click", function () { openComic(path, pos); });
  }

  /** The archive cannot be shown. Say why, and offer the way out if there is one. */
  function showComicBlocked(path, res) {
    wakeChrome();
    var reason = String((res && res.reason) || "unreadable");
    var download = ' <a class="mfr-download" href="/api/library/book/file?path=' +
      encodeURIComponent(path) + '" download>' +
      esc(tr("Herunterladen", "Download")) + "</a>";

    if (reason === "needs_conversion") {
      setStatus(
        esc(tr("Dieses Archiv muss einmalig für die Anzeige vorbereitet werden.",
               "This archive has to be prepared once before it can be shown.")) +
        '<div class="mfr-status-note">' +
        esc(tr("Das passiert nur beim ersten Öffnen. Die Originaldatei bleibt unverändert.",
               "This happens only the first time. The original file is left untouched.")) +
        "</div>" +
        '<button type="button" class="mfr-btn" id="readerComicPrep">' +
        esc(tr("Für die Anzeige vorbereiten", "Prepare for viewing")) + "</button>" +
        // Told here rather than only in Settings: this is the moment the
        // waiting is actually felt, and it is the only moment at which anyone
        // wonders whether it could happen ahead of time.
        '<div class="mfr-status-note mfr-status-tip">' +
        esc(tr("MediaForge kann das auch für die ganze Bibliothek im Voraus erledigen — " +
               "Einstellungen › Mediathek › Comics.",
               "MediaForge can also do this for the whole library up front — " +
               "Settings › Library › Comics.")) +
        "</div>");
      var btn = $id("readerComicPrep");
      if (btn) btn.addEventListener("click", function () { startComicConvert(path); });
      return;
    }
    if (reason === "no_extractor") {
      // Nothing here is the reader's doing and nothing is wrong with the file:
      // the server simply has no program that can open this kind of archive.
      // Naming the missing piece is what turns a dead end into a fixable one.
      setStatus(
        esc(tr("Auf dem Server fehlt ein Programm, das dieses Archiv entpacken kann.",
               "The server is missing a program that can unpack this archive.")) +
        '<div class="mfr-status-note">' +
        esc(tr("CBR und CBA brauchen unrar oder 7-Zip, CB7 braucht 7-Zip. Sobald eines " +
               "davon installiert ist, öffnet sich der Comic hier.",
               "CBR and CBA need unrar or 7-Zip, CB7 needs 7-Zip. Once one of them is " +
               "installed, the comic opens right here.")) +
        "</div>" + download, true);
      return;
    }
    setStatus(esc(tr("Dieses Comic-Archiv lässt sich nicht lesen.",
                     "This comic archive cannot be read.")) + download, true);
  }

  // ---- CBR / CBA -> CBZ, once, on the server ----

  var COMIC_CONVERT_POLL_MS = 1500;
  // Unpacking and repacking a few hundred megabytes of scans is minutes, not
  // seconds -- the give-up line is generous on purpose.
  var COMIC_CONVERT_MAX_WAIT_MS = 600000;

  /** Turn one /api/library/comic/convert/status answer into a state name.
   *
   * The endpoint does not send a "state" field -- it answers with the shape
   * documented on comics/convert.py's conversion_status():
   *
   *     {ok: true,  ready:   true}   the CBZ is on disk, readable now
   *     {ok: true,  native:  true}   readable in place (no conversion needed)
   *     {ok: true,  direct:  true}   a PDF; pdf.js reads it
   *     {ok: true,  pending: true}   a conversion is running (or queued)
   *     {ok: true,  pending: false}  convertible, but nothing is running
   *     {ok: false, reason: "..."}   cannot be prepared
   *
   * This poll used to test `res.state === "done"`, which no response has ever
   * carried -- so a finished conversion was never recognised, the spinner ran
   * until the 10-minute deadline and the user was told the preparation had
   * failed after it had in fact succeeded. Reading the documented shape is the
   * fix; "idle" is called out separately because it is recoverable (see below).
   */
  function comicConvertState(res) {
    if (!res || typeof res !== "object") return "unknown";
    if (res.ok === false) return "failed";
    if (res.ready || res.native || res.direct) return "done";
    if (res.pending) return "running";
    return "idle";
  }

  function startComicConvert(path) {
    // "Try again" (and a second open of the same issue) re-enters here while a
    // poll may still be scheduled. Two loops would double the request rate and
    // race each other into openComic().
    if (_convertTimer) { clearTimeout(_convertTimer); _convertTimer = null; }
    var started = Date.now();
    // reset() clears the timer, but not a status request already out: its
    // answer must not restart the loop (or open this archive) for another book.
    var seq = _openSeq;
    // How often "convertible, but nothing is running" may be answered with a
    // fresh start request before giving up. The opening POST below is
    // fire-and-forget, so it can be lost (offline for a moment, a restart
    // mid-request) with nothing left to notice it -- that used to be a second
    // route into the same ten minutes of spinner. Bounded so a server that
    // accepts the request and then never runs it cannot loop forever.
    var restarts = 0;
    var MAX_RESTARTS = 3;
    setStatus('<div class="mfr-spinner"></div>' +
      esc(tr("Archiv wird vorbereitet…", "Preparing the archive…")) +
      '<div class="mfr-status-note">' +
      esc(tr("Der Comic öffnet sich von selbst, sobald das fertig ist.",
             "The comic opens by itself as soon as this is done.")) + "</div>");

    fetch("/api/library/comic/convert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: path })
    }).catch(function () { /* the poll below reports what actually happened */ });

    function fail(reason) {
      // The one failure that has a better sentence than its own name already.
      if (String(reason || "") === "no_extractor") {
        showComicBlocked(path, { reason: "no_extractor" });
        return;
      }
      // The rest are internal reason codes. The three this poll produces on its
      // own get a sentence -- printing "timeout" at somebody is a log line, not
      // an explanation. Anything the server invents is still shown verbatim,
      // because a code we do not recognise beats no detail at all.
      var notes = {
        timeout: tr("Die Vorbereitung hat zu lange gedauert. Bei sehr großen Archiven kann ein " +
                    "zweiter Versuch helfen.",
                    "Preparing took too long. For very large archives a second attempt can help."),
        not_started: tr("Die Vorbereitung ließ sich nicht starten. Bitte noch einmal versuchen.",
                        "The preparation could not be started. Please try again."),
        network: tr("Die Verbindung zum Server ist abgerissen.",
                    "The connection to the server was lost.")
      };
      var note = notes[String(reason || "")] || (reason ? String(reason) : "");
      setStatus(
        esc(tr("Das Archiv konnte nicht vorbereitet werden.",
               "The archive could not be prepared.")) +
        (note ? '<div class="mfr-status-note">' + esc(note) + "</div>" : "") +
        // A failure worth a second try should not cost a trip back to the shelf
        // and another click on the issue.
        ' <button type="button" class="mfr-btn" id="readerComicRetry">' +
        esc(tr("Erneut versuchen", "Try again")) + "</button>" +
        ' <a class="mfr-download" href="/api/library/book/file?path=' + encodeURIComponent(path) +
        '" download>' + esc(tr("Herunterladen", "Download")) + "</a>", true);
      var retry = $id("readerComicRetry");
      if (retry) retry.addEventListener("click", function () { startComicConvert(path); });
    }

    function poll() {
      if (!_open || _kind !== "comic" || seq !== _openSeq) return;
      fetch(comicApi("convert/status", path, ""))
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (!_open || _kind !== "comic" || seq !== _openSeq) return;
          var state = comicConvertState(res);
          if (state === "done") {
            loadPosition(_bookKey).then(function (pos) {
              if (!_open || _kind !== "comic" || seq !== _openSeq) return;
              openComic(path, pos);
            });
            return;
          }
          if (state === "failed") { fail(res && res.reason); return; }
          if (state === "idle") {
            // Nothing is running and nothing has been produced: the start
            // request never landed. Send it again rather than spending the
            // next ten minutes watching a job that does not exist.
            if (++restarts > MAX_RESTARTS) { fail("not_started"); return; }
            fetch("/api/library/comic/convert", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ path: path })
            }).catch(function () { /* the next poll reports what happened */ });
          }
          if (Date.now() - started > COMIC_CONVERT_MAX_WAIT_MS) { fail("timeout"); return; }
          _convertTimer = setTimeout(poll, COMIC_CONVERT_POLL_MS);
        })
        .catch(function () {
          if (_open && _kind === "comic" && seq === _openSeq) fail("network");
        });
    }
    _convertTimer = setTimeout(poll, COMIC_CONVERT_POLL_MS);
  }

  // ---- EPUB ----

  // ---- location index, kept per file ----
  // epub.js builds its "locations" (a CFI every EPUB_LOC_CHARS characters,
  // which is what turns a position into a percentage) by loading and parsing
  // every section of the book on the main thread: the stutter during the first
  // page turns of a big book on a phone, repeated on every single open. The
  // result depends on nothing but the file, so it is kept in localStorage,
  // keyed by the URL plus the file's validators -- a replaced file gets a new
  // key instead of a stale index. Bounded to EPUB_LOC_MAX books and
  // EPUB_LOC_BUDGET characters in all, least recently used out first:
  // localStorage is shared with every setting the app keeps there.
  var EPUB_LOC_CHARS = 1200;
  var EPUB_LOC_PREFIX = "mf-epubloc:";
  var EPUB_LOC_INDEX = "mf-epubloc-index";   // [[storage key, length], ...], oldest first
  var EPUB_LOC_MAX = 20;
  var EPUB_LOC_BUDGET = 750000;               // characters, about 1.5 MB as stored

  // What identifies the bytes behind a book URL. A converted book's URL does
  // already: the server derives its key from the source's path, mtime and size
  // (books/convert.py). A file served by path can be replaced in place, so its
  // validators are asked for -- one HEAD request, made while the first page is
  // being laid out. "" means unknown: the index is then built and not kept.
  function epubFileVersion(url) {
    if (url.indexOf("/api/library/book/converted/") === 0) return Promise.resolve("converted");
    return fetch(url, { method: "HEAD" }).then(function (r) {
      var etag = r.ok ? r.headers.get("ETag") || "" : "";
      var modified = r.ok ? r.headers.get("Last-Modified") || "" : "";
      if (!etag && !modified) return "";
      return etag + "|" + modified + "|" + (r.headers.get("Content-Length") || "");
    }, function () { return ""; });
  }

  function epubLocIndex() {
    try {
      var list = JSON.parse(localStorage.getItem(EPUB_LOC_INDEX) || "[]");
      return Array.isArray(list) ? list : [];
    } catch (e) { return []; }
  }

  function epubLocGet(key) {
    var value = "";
    try { value = localStorage.getItem(key) || ""; } catch (e) { return ""; }
    if (value) {
      try {
        var list = epubLocIndex().filter(function (e) { return e[0] !== key; });
        list.push([key, value.length]);   // most recently used last
        localStorage.setItem(EPUB_LOC_INDEX, JSON.stringify(list));
      } catch (e) { /* only the eviction order is lost */ }
    }
    return value;
  }

  function epubLocPut(key, value) {
    if (typeof value !== "string" || !value || value.length > EPUB_LOC_BUDGET) return;
    try {
      var list = epubLocIndex().filter(function (e) { return e[0] !== key; });
      var total = value.length;
      list.forEach(function (e) { total += +e[1] || 0; });
      while (list.length && (list.length >= EPUB_LOC_MAX || total > EPUB_LOC_BUDGET)) {
        var gone = list.shift();
        total -= +gone[1] || 0;
        // Only ever one of our own keys, whatever the index says.
        if (String(gone[0]).indexOf(EPUB_LOC_PREFIX) === 0) localStorage.removeItem(gone[0]);
      }
      localStorage.setItem(key, value);
      list.push([key, value.length]);
      localStorage.setItem(EPUB_LOC_INDEX, JSON.stringify(list));
    } catch (e) {
      // Out of quota (or no storage at all): the cache gives way, it must not
      // crowd out the settings stored next to it. The index is written without
      // this entry, so it lists nothing that is not stored.
      try {
        localStorage.removeItem(key);
        localStorage.setItem(EPUB_LOC_INDEX, JSON.stringify((list || []).filter(function (x) {
          return x[0] !== key;
        })));
      } catch (e2) { /* storage unavailable */ }
    }
  }

  // Load the book's locations from the cache, or build them and keep them.
  function loadEpubLocations(book, url, versionPromise) {
    return versionPromise.then(function (version) {
      var key = version ? EPUB_LOC_PREFIX + EPUB_LOC_CHARS + "|" + url + "|" + version : "";
      var cached = key ? epubLocGet(key) : "";
      if (cached) {
        try {
          var list = JSON.parse(cached);
          if (Array.isArray(list)) { book.locations.load(list); return; }
        } catch (e) { /* unreadable entry: built again below and overwritten */ }
      }
      return book.locations.generate(EPUB_LOC_CHARS).then(function () {
        if (key) epubLocPut(key, book.locations.save());
      });
    });
  }

  function openEpub(url, saved, libTried) {
    var seq = _openSeq;
    // epub.js (and JSZip) on first use, same as pdf.js in openPdf().
    if (!window.ePub && !libTried && typeof window.mfLoadLib === "function") {
      setStatus(esc(tr("Buch wird geladen…", "Loading book…")));
      var again = function () { if (_open && seq === _openSeq) openEpub(url, saved, true); };
      window.mfLoadLib("epub").then(again, again);
      return;
    }
    if (!window.ePub) {
      setStatus(esc(tr("Der EPUB-Reader konnte nicht geladen werden.",
                       "The EPUB reader could not be loaded.")), true);
      return;
    }
    setStatus(esc(tr("Buch wird geladen…", "Loading book…")));
    var host = $id("readerEpub");
    host.hidden = false;
    host.innerHTML = "";
    applyLayout();
    _percent = saved.percent || 0;
    try {
      _book = window.ePub(url);
      // The reader's stylesheet belongs into the section before epub.js lays it
      // out. injectStyles() alone comes after it has looked up the page to show,
      // and the text then moved away from that page.
      _book.opened.then(function () {
        this.spine.hooks.serialize.register(function (output, section) {
          section.output = section.output.replace(/<\/head>/i, function (end) {
            return '<style id="' + STYLE_ID + '">' + readerRules() + "</style>" + end;
          });
        });
      }.bind(_book)).catch(function () { /* reported by display() below */ });
      _rendition = _book.renderTo(host, {
        width: "100%",
        height: "100%",
        spread: _twoPages ? "always" : "none",
        minSpreadWidth: 1,         // wide enough or not is decided in applyLayout()
        flow: _prefs.reader_flow === "scrolled" ? "scrolled-doc" : "paginated",
        allowScriptedContent: false
      });
    } catch (e) {
      setStatus(esc(tr("Buch konnte nicht geöffnet werden.", "Could not open the book.")), true);
      return;
    }
    var book = _book;
    var fileVersion = epubFileVersion(url);   // see loadEpubLocations()

    // A CFI is only meaningful inside the exact rendering it came from. The
    // position is deliberately shared across a book's formats, so the CFI
    // saved while reading the EPUB is structurally meaningless in the EPUB
    // converted from the same book's MOBI -- display() rejects, and without
    // this fallback that surfaced as "could not open the book" on a book that
    // opens perfectly well. Losing the position is the right price; refusing
    // to open the book is not.
    var start = saved.location
      ? _rendition.display(saved.location).catch(function () {
          logLostPosition();
          return _rendition.display();
        })
      : _rendition.display();

    start.then(function () {
      // Closed, or another book opened, before the first page was up.
      if (!_open || seq !== _openSeq) return;
      setStatus("");
      startSaveTimer();
      window.MFReaderNotes.refresh();
      // Locations let epub.js report a real percentage instead of "chapter 3
      // of 12". Building them is a full pass over the text, so it happens in
      // the background and the reader stays usable while it runs -- and only
      // once per file (loadEpubLocations).
      loadEpubLocations(book, url, fileVersion).then(function () {
        if (_open && seq === _openSeq) updateEpubProgress();
      }).catch(function () {});
      buildEpubToc();
    }).catch(function () {
      if (!_open || seq !== _openSeq) return;
      setStatus(esc(tr("Buch konnte nicht geöffnet werden.", "Could not open the book.")), true);
    });

    _rendition.on("relocated", function (location) {
      var first = !_epubLocation;
      _epubLocation = (location && location.start && location.start.cfi) || "";
      if (!_anchorHeld || _prefs.reader_flow === "scrolled") _anchor = _epubLocation;
      noteReadingSpeed(location);
      updateChapterLabel(location);
      updateEpubProgress(location, first);
    });
    _rendition.on("rendered", function (section, view) {
      // Reflowed text takes its marks along.
      view.on("resized", function () { window.MFReaderNotes.draw(); });
      window.MFReaderNotes.draw();
    });

    // The book renders inside an iframe, and an iframe is a separate document:
    // its events never reach a listener on the overlay. While reading, the
    // pointer is over exactly that iframe -- so without this hook, moving the
    // mouse or tapping the page could not bring the hidden chrome back, and
    // the only way out would be the keyboard.
    try {
      _rendition.hooks.content.register(function (contents) {
        var doc = contents && contents.document;
        if (!doc) return;
        // Every section is a fresh document and needs the reader's stylesheet
        // of its own; this is the hook that makes typeface, size, spacing and
        // paper survive turning the page into a new chapter.
        injectStyles(contents);
        ["mousemove", "pointerdown", "wheel", "touchstart"].forEach(function (evt) {
          doc.addEventListener(evt, wakeChrome, { passive: true });
        });
        bindBookInput(contents);
      });
    } catch (e) { /* older epub.js without content hooks */ }
  }

  function logLostPosition() {
    // Not shown to the reader: they are at the start of the book, which is
    // self-evident, and a toast for it would be noise on every format switch.
    if (window.console && console.info) {
      console.info("[Reader] saved position does not apply to this file, starting at the beginning");
    }
  }

  // ---- pointer on the book's own page ----

  var TAP_EDGE = 0.22;          // the outer part of a page that turns it
  var TAP_EDGE_MAX = 140;

  /** -1 for the left edge of a stage, 1 for the right one, else 0. */
  function tapSide(x, width) {
    var edge = Math.min(width * TAP_EDGE, TAP_EDGE_MAX);
    return x < edge ? -1 : x > width - edge ? 1 : 0;
  }

  function bindBookInput(contents) {
    var doc = contents.document;
    var timer = null, pressed = false, hadSelection = false;
    var selecting = function () { return !contents.window.getSelection().isCollapsed; };
    var settle = function () {
      clearTimeout(timer);
      // Not while the button is still down: the popup would get in the way.
      timer = setTimeout(function () {
        if (!pressed && contents.document && _rendition) window.MFReaderNotes.selected(contents);
      }, 250);
    };
    // Keys pressed inside the rendered document belong to the reader too --
    // without this, arrow keys stop working the moment the text has focus. Not
    // through epub.js: its listeners are passive, and Ctrl+F opened the
    // browser's search as well.
    doc.addEventListener("keydown", onKey);
    doc.addEventListener("selectionchange", settle);
    doc.addEventListener("pointerdown", function (ev) {
      pressed = ev.pointerType === "mouse";
      hadSelection = selecting();
    });
    ["pointerup", "pointercancel"].forEach(function (name) {
      doc.addEventListener(name, function () { pressed = false; if (selecting()) settle(); });
    });
    // Captured, so that a link inside the book never gets to epub.js, which
    // would follow it without a way back.
    doc.addEventListener("click", function (ev) {
      wakeChrome();
      var link = ev.target.closest && ev.target.closest("a[href]");
      if (link && openBookLink(link, contents, ev)) return;
      // Selecting ends in a click, and so does dropping a selection.
      if (selecting() || hadSelection) return;
      if (closePanels()) return;
      var frame = contents.window.frameElement.getBoundingClientRect();
      var item = window.MFReaderNotes.at(ev.clientX, ev.clientY);
      if (item) { window.MFReaderNotes.open(item); return; }
      if (_prefs.reader_flow === "scrolled") return;
      var stage = $id("readerEpub").getBoundingClientRect();
      var side = tapSide(ev.clientX + frame.left - stage.left, stage.width);
      if (side < 0) goLeft(); else if (side > 0) goRight();
    }, true);
  }

  /** Put away what a click somewhere else dismisses; true when there was something. */
  function closePanels() {
    var had = false;
    if (window.MFReaderNotes.isOpen()) { window.MFReaderNotes.close(); had = true; }
    if (!$id("readerSheet").hidden) { toggleSheet(false); had = true; }
    if (!$id("readerToc").hidden && !panelDocked()) { toggleToc(false); had = true; }
    return had;
  }

  // ---- links inside the book ----

  var NOTE_MAX = 700;           // characters: longer than this is not a footnote
  var NOTEREF_MAX = 4000;       // unless the book says that it is one

  /** The section an href of the book points to; `from` is where it is written. */
  function sectionOf(href, from) {
    var path = String(href || "").split("#")[0];
    if (!path) return from || null;
    try { path = decodeURIComponent(new URL(path, "http://b/" + (from ? from.href : "")).pathname.slice(1)); }
    catch (e) { /* taken as it is */ }
    var found = _book.spine.get(path);
    if (found) return found;
    // Contents written relative to another folder than the one of the package.
    var tail = path.split("/").pop();
    _book.spine.each(function (section) {
      if (!found && section.href.split("/").pop() === tail) found = section;
    });
    return found || null;
  }

  function hasType(el, name) {
    return (el.getAttribute("epub:type") || "").split(/\s+/).indexOf(name) !== -1 ||
           el.getAttribute("role") === "doc-" + name;
  }

  /** Follow a link of the book, or show the footnote it stands for. False: not ours. */
  function openBookLink(link, contents, ev) {
    var href = link.getAttribute("href");
    if (/^[a-z][a-z0-9+.-]*:/i.test(href)) return false;
    ev.preventDefault();
    ev.stopPropagation();
    var from = _book.spine.get(contents.sectionIndex);
    var section = sectionOf(href, from);
    if (!section) return true;
    var id = href.indexOf("#") < 0 ? "" : href.slice(href.indexOf("#") + 1);
    try { id = decodeURIComponent(id); } catch (e) { /* taken as it is */ }
    var go = function () { jumpEpub(section.href + (id ? "#" + id : "")); };
    var sure = hasType(link, "noteref");
    // A note's own link back up is not a reference to a note.
    if (!id || hasType(link, "backlink") || (!sure && link.textContent.trim().length > 8)) { go(); return true; }
    var same = section === from;
    var seq = _openSeq;
    var frame = contents.window.frameElement.getBoundingClientRect(), r = link.getBoundingClientRect();
    var rect = { left: r.left + frame.left, right: r.right + frame.left,
                 top: r.top + frame.top, bottom: r.bottom + frame.top };
    (same ? Promise.resolve(contents.document) : _book.load(section.url)).then(function (doc) {
      if (!_open || seq !== _openSeq) return;
      var text = noteText(doc.getElementById(id), link, same, section.index > from.index, sure);
      if (text) window.MFReaderNotes.showText(text, rect, go); else go();
    }).catch(function () { if (_open && seq === _openSeq) go(); });
    return true;
  }

  /** The words of the note at `target`, "" when that is no footnote. */
  function noteText(target, link, same, later, sure) {
    if (!target) return "";
    // Notes come after the text that refers to them; the other direction is a way back.
    if (!sure && (same ? !(link.compareDocumentPosition(target) & 4) : !later)) return "";
    var box = target.closest("aside, li, dd, p, div, section, td") || target;
    if (/^(section|div)$/i.test(box.localName) && box !== target) box = target;
    if (!sure && (/^h[1-6]$/i.test(target.localName) || box.querySelector("h1, h2, h3, h4, h5, h6"))) return "";
    box = box.cloneNode(true);
    Array.prototype.forEach.call(box.querySelectorAll("a"), function (a) {
      if (hasType(a, "backlink") || /^[↩↑←\uFE0E\s]+$/.test(a.textContent)) a.remove();
    });
    var text = box.textContent.replace(/\s+/g, " ").trim();
    return text.length > (sure ? NOTEREF_MAX : NOTE_MAX) ? "" : text;
  }

  // ---- progress ----

  /** Is the index there? It is filled section by section, and until the last one
   *  is in, epub.js answers every question with 0. */
  function locationsReady() { return _book.locations.total > 0; }

  function updateEpubProgress(location, first) {
    if (!_book || !_rendition) return;
    location = location || _rendition.location;
    try {
      if (location && location.atEnd) {
        _percent = 100;
      } else if (locationsReady()) {
        if (_epubLocation) _percent = (_book.locations.percentageFromCfi(_epubLocation) || 0) * 100;
      } else if (location && location.start && !first) {
        // Until the index is there every section counts the same. The page the
        // book opens on keeps the percentage it was saved with.
        var at = location.start;
        _percent = (at.index + (at.displayed.page - 1) / at.displayed.total) / _book.spine.length * 100;
      }
    } catch (e) { /* locations not ready yet */ }
    updateProgressUi();
    $id("readerTimeLeft").textContent = timeLeftText(location);
  }

  // ---- how long the chapter still takes ----

  var CPM_KEY = "mf-reader-cpm";
  var CPM_MIN = 250, CPM_MAX = 4000;   // characters a minute somebody can be reading at
  var _cpm = 0;
  var _turn = null;             // {cfi, at, chars}: the page on screen and since when
  var _turning = false;         // the next move is a page turn, not a jump

  function readingSpeed() {
    if (!_cpm) {
      try { _cpm = parseFloat(localStorage.getItem(CPM_KEY)); } catch (e) { /* private mode */ }
      if (!(_cpm >= CPM_MIN && _cpm <= CPM_MAX)) _cpm = 1200;
    }
    return _cpm;
  }

  /** Characters on one page of the section on screen, 0 when unknown. */
  function pageChars(location) {
    var view = _rendition.views().find({ index: location.start.index });
    var total = location.start.displayed.total;
    return view && view.contents && total ? view.contents.document.body.textContent.length / total : 0;
  }

  function noteReadingSpeed(location) {
    if (!location || !location.start || (_turn && _turn.cfi === location.start.cfi)) return;
    var now = Date.now();
    if (_turning && _turn && _turn.chars > 200) {
      var cpm = _turn.chars / ((now - _turn.at) / 60000);
      // Leafing through and pages left open say nothing about reading.
      if (cpm >= CPM_MIN && cpm <= CPM_MAX) {
        _cpm = readingSpeed() * 0.85 + cpm * 0.15;
        try { localStorage.setItem(CPM_KEY, String(Math.round(_cpm))); } catch (e) { /* private mode */ }
      }
    }
    _turning = false;
    var pages = location.end.index === location.start.index
      ? location.end.displayed.page - location.start.displayed.page + 1 : 1;
    _turn = { cfi: location.start.cfi, at: now, chars: pageChars(location) * pages };
  }

  /** The page of its section a contents entry starts on; 0 when that cannot be told. */
  function entryPage(entry, view) {
    if (!entry.id) return 1;
    var el = view.contents.document.getElementById(entry.id);
    if (!el || (_book.package.metadata.direction || "ltr") !== "ltr") return 0;
    var box = el.getBoundingClientRect();
    return 1 + (_prefs.reader_flow === "scrolled" ? Math.floor(box.top / $id("readerEpub").clientHeight)
                                                  : Math.floor(box.left / _rendition._layout.pageWidth));
  }

  /** Minutes to the next entry of the contents, null when that cannot be told. */
  function minutesLeft(location) {
    if (!location || !location.start || _tocAt < 0) return null;
    var here = location.start, view = _rendition.views().find({ index: here.index });
    var chars = pageChars(location);
    if (!chars) return null;
    var next = _tocEntries[_tocAt + 1];
    if (next && next.index < here.index) return null;
    var until = here.displayed.total + 1;
    if (next && next.index === here.index) {
      until = entryPage(next, view);
      if (until <= here.displayed.page) return null;
    }
    var left = chars * (until - here.displayed.page);
    // Sections the contents do not name belong to the chapter as well.
    for (var i = here.index + 1, end = next ? next.index : _book.spine.length; i < end; i++) {
      if (!locationsReady()) return null;
      var base = "epubcfi(" + _book.spine.get(i).cfiBase + "!";
      left += EPUB_LOC_CHARS * _book.locations._locations.filter(function (cfi) {
        return cfi.indexOf(base) === 0;
      }).length;
    }
    return left / readingSpeed();
  }

  function timeLeftText(location) {
    var minutes = minutesLeft(location);
    if (minutes === null) return "";
    if (minutes < 1) return tr("noch unter 1 Min. im Kapitel", "under 1 min left in the chapter");
    minutes = Math.round(minutes);
    return tr("noch " + minutes + " Min. im Kapitel", minutes + " min left in the chapter");
  }

  // ---- contents ----

  var _tocEntries = [];         // {href, label, depth, index: section, id: anchor in it}
  var _tocAt = -1;              // the one that is on screen
  var _tocScanned = false;   // the spine fallback has already run (or is running)

  /** The entry a place in the book belongs to. `doc` and `node` tell the entries
   *  of one section apart; without them its first one counts. */
  function tocAt(index, doc, node) {
    var at = -1;
    _tocEntries.forEach(function (entry, i) {
      if (entry.index < 0 || entry.index > index) return;
      if (at >= 0 && _tocEntries[at].index > entry.index) return;
      if (entry.index === index && entry.id) {
        if (!doc && at >= 0 && _tocEntries[at].index === index) return;
        var el = doc && doc.getElementById(entry.id);
        if (el && node && (el.compareDocumentPosition(node) & 2)) return;
      }
      at = i;
    });
    return at;
  }

  function chapterName(index, doc, node) {
    var at = tocAt(index, doc, node);
    return at < 0 ? "" : _tocEntries[at].label;
  }

  function updateChapterLabel(location) {
    if (!_tocEntries.length || !location || !location.start) return;
    // Judged by the end of the page, so a chapter that starts on it counts.
    var end = location.end, range = null;
    try { range = _rendition.getRange(end.cfi); } catch (e) { /* first entry of the section */ }
    _tocAt = tocAt(end.index, range && range.startContainer.ownerDocument, range && range.startContainer);
    _chapterLabel = _tocAt < 0 ? "" : _tocEntries[_tocAt].label;
    markCurrentChapter();
  }

  function markCurrentChapter() {
    Array.prototype.forEach.call($id("readerChapters").querySelectorAll("[data-toc]"), function (btn, i) {
      btn.classList.toggle("is-current", i === _tocAt);
    });
  }

  /** Flatten epub.js's nested navigation into rows that carry their depth. */
  function flattenNav(items, depth, out) {
    (items || []).forEach(function (item) {
      out.push({
        href: item.href,
        label: (item.label || "").trim() || "?",
        depth: Math.min(depth, 2)
      });
      if (item.subitems && item.subitems.length) flattenNav(item.subitems, depth + 1, out);
    });
    return out;
  }

  function renderChapters(entries, note) {
    var list = $id("readerChapters");
    if (!list) return;
    if (!entries.length) {
      list.innerHTML = '<p class="mfr-toc-empty">' + esc(note ||
        tr("Dieses Buch hat kein Inhaltsverzeichnis.", "This book has no table of contents.")) + "</p>";
      return;
    }
    entries.forEach(function (entry) {
      var section = sectionOf(entry.href);
      entry.index = section ? section.index : -1;
      entry.id = (entry.href || "").split("#")[1] || "";
    });
    list.innerHTML = entries.map(function (item) {
      return '<button type="button" class="mfr-toc-item" data-toc data-depth="' + (item.depth || 0) +
        '">' + esc(item.label) + "</button>";
    }).join("");
    Array.prototype.forEach.call(list.querySelectorAll("[data-toc]"), function (btn, i) {
      btn.addEventListener("click", function () {
        var entry = entries[i];
        var section = _book.spine.get(entry.index);
        if (entry.index < 0 || !section) return;
        jumpEpub(section.href + (entry.id ? "#" + entry.id : ""));
        leavePanel();
      });
    });
    try {
      if (_rendition && _rendition.location) {
        updateChapterLabel(_rendition.location);
        updateEpubProgress();
      }
    } catch (e) { /* location not settled yet */ }
  }

  function buildEpubToc() {
    if (!_book) return;
    // The navigation can arrive after this book was closed or another one
    // opened; it must not put its chapters into the next book's list.
    var seq = _openSeq;
    _book.loaded.navigation.then(function (nav) {
      if (!_open || seq !== _openSeq) return;
      _tocEntries = flattenNav((nav && nav.toc) || [], 0, []);
      if (_tocEntries.length) {
        _tocScanned = true;
        renderChapters(_tocEntries);
      } else {
        // Nothing yet. The spine walk below can supply a list, but it opens
        // every section of the book to do it, so it waits until the reader
        // actually asks for the chapter list.
        renderChapters([], tr("Kapitel werden beim Öffnen der Liste ermittelt.",
                              "Chapters are worked out when you open the list."));
      }
    }).catch(function () {
      if (!_open || seq !== _openSeq) return;
      renderChapters([], tr("Kapitel werden beim Öffnen der Liste ermittelt.",
                            "Chapters are worked out when you open the list."));
    });
  }

  // A book with no navigation document is not a book without chapters -- it is
  // usually a converted Kindle file, where the chapter structure survives only
  // as the headings inside each section. Reading those back is what turns "no
  // table of contents" into a usable list.
  var _MAX_SPINE_SCAN = 400;

  function ensureSpineToc() {
    if (_tocScanned || !_book || !_book.spine) return;
    _tocScanned = true;
    var sections = [];
    try {
      _book.spine.each(function (section) { sections.push(section); });
    } catch (e) { return; }
    if (!sections.length) return;
    renderChapters([], tr("Kapitel werden gelesen…", "Reading chapters…"));

    // Same guard as everywhere else that finishes late: once this book is
    // closed or replaced, the walk stops opening its sections and its result
    // is dropped instead of becoming the next book's chapter list.
    var seq = _openSeq;
    var stale = function () { return !_open || seq !== _openSeq; };
    var entries = [];
    var chain = Promise.resolve();
    sections.slice(0, _MAX_SPINE_SCAN).forEach(function (section, index) {
      chain = chain.then(function () {
        if (stale()) return;
        return section.load(_book.load.bind(_book)).then(function (doc) {
          var heading = null;
          try { heading = doc && doc.querySelector && doc.querySelector("h1, h2, h3, title"); }
          catch (e) { heading = null; }
          var label = heading ? String(heading.textContent || "").replace(/\s+/g, " ").trim() : "";
          if (label.length > 90) label = label.slice(0, 90) + "…";
          // A section with no heading still deserves a row: it is the only way
          // to reach the front matter or an unnamed interlude.
          entries.push({
            href: section.href,
            label: label || (tr("Abschnitt ", "Section ") + (index + 1)),
            depth: 0
          });
          try { section.unload(); } catch (e) { /* already gone */ }
        }).catch(function () { /* an unreadable section is simply skipped */ });
      });
    });
    chain.then(function () {
      if (stale()) return;
      _tocEntries = entries;
      renderChapters(entries);
    });
  }

  // ---- bookmarks ----
  // A position and a bookmark are different promises. The position is written
  // every few seconds and answers "where did I stop"; a bookmark is chosen and
  // answers "take me back here", so nothing but the reader may remove one.

  var _bookmarks = [];

  function currentLocation() {
    if (_kind === "pdf") return String(_pdfPage);
    // A comic's position is a page NUMBER, 1-based, exactly like the PDF's --
    // so a novel read as a PDF and a scan read as a CBZ speak the same
    // language, and a bookmark from one still means something in the other.
    // The pages of a strip can be many screens long: "3.50" is the middle of one.
    if (_kind === "comic" && comicStripOn() && _comicCount) return (_comicPage + 1 + _stripInto).toFixed(2);
    if (_kind === "comic") return _comicCount ? String(_comicPage + 1) : "";
    return _epubLocation;
  }

  /** The bookmark on the page, or on what is to be seen of a strip. */
  function markOnScreen() {
    var from = currentLocation(), to = null;
    if (_kind === "comic" && _comicCount) {
      var host = $id("readerComic"), strip = stripEl();
      var end = strip ? stripPlace(host, strip, host.clientHeight) : null;
      to = end ? end.page + 1 + end.into : _comicPage + 1 + comicSpreadSpan(_comicPage);
    }
    return _bookmarks.find(function (b) {
      return to === null ? b.location === from : b.kind === "comic" && +b.location >= +from && +b.location < to;
    });
  }

  /** Reflect "this page is bookmarked" in the header button and the ribbon. */
  function syncMarkState() {
    var marked = !!markOnScreen();
    var btn = $id("readerMarkBtn");
    if (btn) {
      btn.classList.toggle("is-marked", marked);
      btn.setAttribute("aria-pressed", marked ? "true" : "false");
    }
    var ribbon = $id("readerMark");
    if (ribbon) ribbon.classList.toggle("is-on", marked);
  }

  function loadBookmarks() {
    if (!_bookKey) return Promise.resolve();
    // A slow answer for a book that has since been closed (or replaced) must
    // not hand its bookmarks to the book now on screen.
    var seq = _openSeq;
    return fetch("/api/reading/bookmarks?book=" + encodeURIComponent(_bookKey))
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (data) {
        if (!_open || seq !== _openSeq) return;
        _bookmarks = (data && data.bookmarks) || [];
        renderBookmarks();
        syncMarkState();
      })
      .catch(function () { /* a missing list must not stop the book opening */ });
  }

  function toggleBookmark() {
    var location = currentLocation();
    wakeChrome();
    if (!location) return;
    var there = markOnScreen();
    if (there) { removeBookmark(there.location); return; }

    var label = _chapterLabel ||
      (_kind === "pdf" ? tr("Seite ", "Page ") + _pdfPage :
       _kind === "comic" && !comicStripOn() ? tr("Seite ", "Page ") + (_comicPage + 1) : "");
    var entry = {
      location: location, kind: _kind, label: label,
      percent: Math.max(0, Math.min(100, _percent))
    };
    // Optimistic: the mark appears the moment it is asked for, and a failed
    // write takes it away again. Waiting for the round trip makes the button
    // feel broken on a slow connection.
    _bookmarks.push(entry);
    sortBookmarks();
    renderBookmarks();
    syncMarkState();

    fetch("/api/reading/bookmark", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        book: _bookKey, location: location, kind: _kind,
        label: label, percent: entry.percent
      })
    }).then(function (r) { return r.ok ? r.json() : { error: "http" }; })
      .then(function (res) {
        if (!res || !res.error) return;
        _bookmarks = _bookmarks.filter(function (b) { return b !== entry; });
        renderBookmarks();
        syncMarkState();
      })
      .catch(function () {
        _bookmarks = _bookmarks.filter(function (b) { return b !== entry; });
        renderBookmarks();
        syncMarkState();
      });
  }

  function removeBookmark(location) {
    _bookmarks = _bookmarks.filter(function (b) { return b.location !== location; });
    renderBookmarks();
    syncMarkState();
    fetch("/api/reading/bookmark/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ book: _bookKey, location: location })
    }).catch(function () { /* it is gone from the list either way */ });
  }

  function sortBookmarks() {
    _bookmarks.sort(function (a, b) { return (a.percent || 0) - (b.percent || 0); });
  }

  function goToPlace(entry) {
    if (entry.kind === "pdf") pdfGoTo(parseInt(entry.location, 10) || 1, false);
    else if (entry.kind === "comic") comicGoTo((parseFloat(entry.location) || 1) - 1);
    else if (_rendition) showEpub(entry.location).catch(function () {});
  }

  // ---- jumping, and the way back ----
  // Whatever leaves the page other than by turning it offers the place it left
  // for a while. Several jumps in a row are one search for something: the
  // place to go back to stays the one where the reading stopped.

  var BACK_MS = 20000;
  var _back = null;             // {location, kind}
  var _backTimer = null;

  function rememberPlace() {
    var location = currentLocation();
    if (!_back && location) {
      _back = { location: location, kind: _kind };
      $id("readerBackLabel").textContent = !seekPages()
        ? tr("Zurück zu ", "Back to ") + Math.round(_percent) + "%"
        : tr("Zurück zu Seite ", "Back to page ") + location;
    }
    $id("readerBack").hidden = !_back;
    clearTimeout(_backTimer);
    _backTimer = setTimeout(forgetPlace, BACK_MS);
  }

  function forgetPlace() {
    clearTimeout(_backTimer);
    _back = null;
    var btn = $id("readerBack");
    if (document.activeElement === btn) $id("readerShell").focus({ preventScroll: true });
    btn.hidden = true;
  }

  function goBack() {
    var place = _back;
    forgetPlace();
    if (place) goToPlace(place);
  }

  /** Go to an href or CFI of the book. Resolves once it is on screen. */
  function jumpEpub(target) {
    if (!_rendition) return Promise.resolve();
    rememberPlace();
    return showEpub(target).catch(function () {
      _anchor = _epubLocation;
      showNote(tr("Diese Stelle gibt es in dieser Datei nicht.", "This file does not have that place."));
    }).then(function () { return new Promise(function (done) { requestAnimationFrame(done); }); });
  }

  // ---- the progress line ----

  var SEEK_STEPS = 1000;        // steps the line has for a book without fixed pages
  var _seeking = false;         // it is being dragged; the book must not move it

  function seekPages() {
    if (_kind === "pdf") return _pdf ? _pdf.numPages : 0;
    return _kind === "comic" && !comicStripOn() ? _comicCount : 0;
  }

  /** What lies at a part (0..1) of the book: {target, index}. */
  function epubAt(part) {
    if (locationsReady()) {
      var cfi = _book.locations.cfiFromPercentage(part);
      return { target: cfi, index: _book.spine.get(cfi).index };
    }
    var section = _book.spine.get(Math.min(_book.spine.length - 1, Math.floor(part * _book.spine.length)));
    return { target: section.href, index: section.index };
  }

  function seekText(value) {
    if (seekPages()) return tr("Seite ", "Page ") + value + " / " + seekPages();
    var name = _kind === "epub" ? chapterName(epubAt(value / SEEK_STEPS).index) : "";
    return Math.round(value / SEEK_STEPS * 100) + "%" + (name ? " · " + name : "");
  }

  function syncSeek() {
    var line = $id("readerSeek");
    if (_seeking) return;
    // The line works as soon as the book is on screen, which is when saving starts.
    line.disabled = !_saveTimer;
    var pages = seekPages();
    line.min = pages ? 1 : 0;
    line.max = pages || SEEK_STEPS;
    line.dir = comicRtl() ? "rtl" : "ltr";
    line.value = !pages ? Math.round(_percent * SEEK_STEPS / 100) : _kind === "pdf" ? _pdfPage : _comicPage + 1;
    if (!line.disabled) line.setAttribute("aria-valuetext", seekText(+line.value));
    fillSeek();
  }

  function fillSeek() {
    var line = $id("readerSeek");
    var part = (line.value - line.min) / (line.max - line.min) || 0;
    // On the shell: the line at the edge of a comic goes by it as well.
    $id("readerShell").style.setProperty("--mfr-at", part * 100 + "%");
    return part;
  }

  function onSeekInput() {
    var line = $id("readerSeek"), label = $id("readerSeekLabel");
    _seeking = true;
    var part = fillSeek();
    label.textContent = seekText(+line.value);
    label.hidden = false;
    if (line.dir === "rtl") part = 1 - part;
    // Above the thumb, but never over the edge of the reader.
    var shell = $id("readerShell").getBoundingClientRect(), box = line.getBoundingClientRect();
    var half = label.offsetWidth / 2;
    var x = box.left - shell.left + 8 + part * (box.width - 16);
    label.style.left = Math.max(half + 8, Math.min(shell.width - half - 8, x)) + "px";
    wakeChrome();
  }

  function onSeekDone() {
    var value = +$id("readerSeek").value;
    $id("readerSeekLabel").hidden = true;
    if (!_seeking) return;
    _seeking = false;
    if (_kind === "epub") { if (_rendition) jumpEpub(epubAt(value / SEEK_STEPS).target); return; }
    rememberPlace();
    if (seekPages()) goToPlace({ kind: _kind, location: value });
    else comicGoToPart(value / SEEK_STEPS);
  }

  var _TRASH_SVG =
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2m-9 0v14a2 2 0 002 2h6' +
    'a2 2 0 002-2V6"/></svg>';

  function renderBookmarks() {
    var host = $id("readerBookmarks");
    if (!host) return;
    // A CFI written by the EPUB means nothing to the PDF of the same book, so
    // only the ones this engine can actually jump to are offered.
    var usable = _bookmarks.filter(function (b) { return (b.kind || "epub") === _kind; });
    if (!usable.length) {
      host.innerHTML = '<p class="mfr-toc-empty">' + esc(
        tr("Noch keine Lesezeichen. Das Symbol oben setzt eines auf dieser Seite.",
           "No bookmarks yet. The icon at the top sets one on this page.")) + "</p>";
      return;
    }

    host.innerHTML = usable.map(function (entry, index) {
      var pct = Math.round(entry.percent || 0);
      return '<div class="mfr-toc-row">' +
        '<button type="button" class="mfr-toc-item" data-mark="' + index + '">' +
          esc(entry.label || tr("Lesezeichen", "Bookmark")) +
          '<span class="mfr-toc-when">' + pct + "%</span>" +
        "</button>" +
        '<button type="button" class="mfr-toc-del" data-drop="' + index + '" ' +
          'aria-label="' + esc(tr("Lesezeichen entfernen", "Remove bookmark")) + '">' +
          _TRASH_SVG + "</button>" +
        "</div>";
    }).join("");

    Array.prototype.forEach.call(host.querySelectorAll("[data-mark]"), function (btn) {
      btn.addEventListener("click", function () {
        rememberPlace();
        goToPlace(usable[parseInt(btn.getAttribute("data-mark"), 10)]);
        leavePanel();
      });
    });
    Array.prototype.forEach.call(host.querySelectorAll("[data-drop]"), function (btn) {
      btn.addEventListener("click", function () {
        removeBookmark(usable[parseInt(btn.getAttribute("data-drop"), 10)].location);
      });
    });
  }

  // ---- navigation ----

  function next() {
    if (_kind === "comic") comicNext();
    else if (_kind === "epub" && _rendition) { _turning = true; _anchorHeld = false; _rendition.next(); }
    else if (_kind === "pdf" && _pdf && _pdfPage >= _pdf.numPages) openChapter("next");
    else if (_kind === "pdf") pdfGoTo(_pdfPage + 1);
  }
  function prev() {
    if (_kind === "comic") comicPrev();
    else if (_kind === "epub" && _rendition) { _anchorHeld = false; _rendition.prev(); }
    else if (_kind === "pdf" && _pdf && _pdfPage <= 1) openChapter("prev");
    else if (_kind === "pdf") pdfGoTo(_pdfPage - 1);
  }
  // What sits or points left or right on screen, as opposed to next and prev,
  // which follow the story.
  function goLeft() { if (comicRtl()) next(); else prev(); }
  function goRight() { if (comicRtl()) prev(); else next(); }

  function toggleSheet(force) {
    var sheet = $id("readerSheet");
    var btn = $id("readerSheetBtn");
    if (!sheet) return;
    var show = force === undefined ? sheet.hidden : force;
    if (show === !sheet.hidden) return;
    sheet.hidden = !show;
    if (btn) {
      btn.setAttribute("aria-expanded", show ? "true" : "false");
      btn.classList.toggle("active", show);
    }
    wakeChrome();
  }

  function syncSheet() {
    var pairs = [
      ["#readerFont [data-font]", "data-font", _prefs.reader_face],
      ["#readerLead [data-lead]", "data-lead", _prefs.reader_lead],
      ["#readerWidth [data-width]", "data-width", _prefs.reader_width],
      ["#readerThemes [data-theme]", "data-theme", paper()],
      ["#readerFlow [data-flow]", "data-flow", _prefs.reader_flow],
      ["#readerPages [data-pages]", "data-pages", _twoPages ? "two" : "one"],
      ["[data-pdf-fit]", "data-pdf-fit", _pdfZoom],
      ["#readerPdfDark [data-pdf-dark]", "data-pdf-dark", _prefs.reader_pdf_dark],
      ["#readerComicPages [data-comic-spread]", "data-comic-spread",
        comicMode()],
      ["#readerComicDir [data-comic-dir]", "data-comic-dir", _comicPrefs.dir],
      ["#readerComicCover [data-comic-cover]", "data-comic-cover", _comicPrefs.cover],
      ["#readerComicFit [data-comic-fit]", "data-comic-fit", _comicPrefs.fit]
    ];
    pairs.forEach(function (p) {
      Array.prototype.forEach.call(document.querySelectorAll(p[0]), function (b) {
        var on = b.getAttribute(p[1]) === String(p[2]);
        b.classList.toggle("active", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
    });
    var label = $id("readerSizeLabel");
    if (label) label.textContent = _prefs.reader_font + "%";
    var zoomLabel = $id("readerComicZoomLabel");
    if (zoomLabel) zoomLabel.textContent = _comicPrefs.zoom + "%";
    if ($id("readerComic").clientWidth) {
      Array.prototype.forEach.call(document.querySelectorAll('[data-strip-width="reset"]'), function (b) {
        b.textContent = stripPercent() + "%";
      });
    }
    $id("readerPaceLabel").textContent = _comicPrefs.pace;
    Array.prototype.forEach.call(document.querySelectorAll('[data-pdf-zoom="reset"]'), function (b) {
      b.textContent = pdfPercent() + "%";
    });
  }

  /** Which controls this engine actually has. */
  function applyModeVisibility() {
    // Chapters, highlights and everything about type only mean something for
    // reflowable text; a PDF has fixed pages, a comic not even text.
    Array.prototype.forEach.call(document.querySelectorAll("[data-reader-epub-only]"),
      function (el) { el.hidden = _kind !== "epub"; });
    Array.prototype.forEach.call(document.querySelectorAll("[data-reader-comic-only]"),
      function (el) { el.hidden = _kind !== "comic"; });
    Array.prototype.forEach.call(document.querySelectorAll("[data-reader-pdf-only]"),
      function (el) { el.hidden = _kind !== "pdf"; });
    Array.prototype.forEach.call(document.querySelectorAll("[data-reader-text-only]"),
      function (el) { el.hidden = _kind === "comic"; });
    // Where the cover sits is only a question once there are two pages to sit
    // between.
    var coverRow = $id("readerComicCoverRow");
    if (coverRow) coverRow.hidden = _kind !== "comic" || comicMode() !== "double";
    // A strip has a width instead of a zoom and always runs down.
    var strip = comicStripOn();
    ["readerComicDirRow", "readerComicFitRow", "readerComicZoomRow"].forEach(function (id) {
      $id(id).hidden = _kind !== "comic" || strip;
    });
    ["readerStripRow", "readerPaceRow", "readerStripZoom", "readerAuto"].forEach(function (id) {
      $id(id).hidden = !strip;
    });
    ["readerPrevBtn", "readerNextBtn"].forEach(function (id) { $id(id).hidden = strip; });
    var listed = _kind !== "epub" && _chapters.length > 1;
    $id("readerTabToc").hidden = _kind !== "epub" && !listed;
    var stage = $id("readerStage");
    if (stage) stage.classList.toggle("is-strip", strip);
    // A scrolled book has one column, and a phone has room for one.
    var scrolled = _kind === "epub" && _prefs.reader_flow === "scrolled";
    $id("readerPagesRow").hidden = _kind !== "epub" || scrolled || stage.clientWidth < TWO_PAGES_MIN_W;
    var shell = $id("readerShell");
    shell.setAttribute("data-kind", _kind);
    shell.classList.toggle("is-scrolled", scrolled);
    shell.classList.toggle("is-pdf-dark", _kind === "pdf" && _prefs.reader_pdf_dark === "1");
    // The buttons keep their side of the screen, so their names swap.
    var rtl = comicRtl();
    shell.classList.toggle("is-rtl", rtl);
    [["readerPrev", !rtl], ["readerPrevBtn", !rtl], ["readerNext", rtl], ["readerNextBtn", rtl]]
      .forEach(function (b) {
        var el = $id(b[0]);
        if (el) el.setAttribute("aria-label", b[1] ? _turnLabels.prev : _turnLabels.next);
      });
    [["readerPrevChapter", !rtl], ["readerNextChapter", rtl]].forEach(function (b) {
      var btn = $id(b[0]), name = b[1] ? _turnLabels.prevChapter : _turnLabels.nextChapter;
      btn.hidden = !listed && !_online;
      btn.disabled = !chapterAt(b[1] ? "prev" : "next");
      btn.title = name;
      btn.setAttribute("aria-label", name);
    });
  }

  function chapterLeft() { openChapter(comicRtl() ? "next" : "prev"); }
  function chapterRight() { openChapter(comicRtl() ? "prev" : "next"); }

  // ---- side panel ----

  var _tab = "toc";

  /** On a wide screen the panel stands next to the page and stays open. */
  function panelDocked() { return window.matchMedia("(min-width: 1200px)").matches; }

  /** After a jump out of the panel: get it out of the way where it covers the page. */
  function leavePanel() { if (!panelDocked()) toggleToc(false); }

  function toggleToc(force) {
    var panel = $id("readerToc");
    var show = force === undefined ? panel.hidden : force;
    if (show === !panel.hidden) return;
    var hadFocus = panel.contains(document.activeElement);
    panel.hidden = !show;
    $id("readerShell").classList.toggle("has-panel", show);
    $id("readerTocBtn").setAttribute("aria-expanded", show ? "true" : "false");
    $id("readerTocBtn").classList.toggle("active", show);
    if (show) showTab(_tab);
    else if (hadFocus) $id("readerTocBtn").focus({ preventScroll: true });
    if (panelDocked() && _open) onResize();
    if (show) wakeChrome();
  }

  function showTab(tab) {
    var buttons = Array.prototype.filter.call(document.querySelectorAll("#readerTabs [data-tab]"),
      function (b) { return !b.hidden; });
    // Not every kind of book has every list.
    if (!buttons.some(function (b) { return b.getAttribute("data-tab") === tab; })) tab = "marks";
    _tab = tab;
    buttons.forEach(function (b) {
      var on = b.getAttribute("data-tab") === tab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
      if (on && tab !== "search") b.focus({ preventScroll: true });
    });
    Array.prototype.forEach.call(document.querySelectorAll("#readerToc [data-pane]"), function (pane) {
      pane.hidden = pane.getAttribute("data-pane") !== tab;
    });
    // Deriving a chapter list from the spine means opening every section of
    // the book, so it happens the first time someone asks to see the list --
    // never on the way to the first page.
    if (tab === "toc" && _kind === "epub") ensureSpineToc();
    else if (tab === "toc") renderChapterList();
    if (tab === "toc") {
      var now = $id("readerChapters").querySelector(".is-current");
      if (now) now.scrollIntoView({ block: "center" });
    }
    if (tab === "search") $id("readerSearchInput").select();
  }

  function openSearch() {
    if (_kind === "comic") return;
    toggleSheet(false);
    _tab = "search";
    if ($id("readerToc").hidden) toggleToc(true); else showTab("search");
  }

  // What reader_text.js searches: a section of an EPUB, a page of a PDF.
  var _search = {
    parts: function () {
      return _kind === "pdf" ? (_pdf ? _pdf.numPages : 0) : _rendition && _saveTimer ? _book.spine.length : 0;
    },
    find: function (i, re, max) {
      var text = window.MFReaderText;
      if (_kind === "pdf") {
        return pdfPageText(i + 1).then(function (words) {
          return text.matches(words, re, max).map(function (m, nth) {
            return { group: tr("Seite ", "Page ") + (i + 1), excerpt: text.excerpt(words, m),
                     page: i + 1, nth: nth, re: re };
          });
        });
      }
      var section = _book.spine.get(i);
      return _book.load(section.url).then(function (doc) {
        var body = doc.querySelector("body");
        if (!body) return [];
        var index = text.indexText(body);
        return text.matches(index.text, re, max).map(function (m) {
          var range = text.rangeOf(index, m[0], m[1]);
          return { group: chapterName(i, doc, range.startContainer) || tr("Abschnitt ", "Section ") + (i + 1),
                   excerpt: text.excerpt(index.text, m), cfi: section.cfiFromRange(range) };
        });
      });
    },
    go: function (hit) {
      if (hit.page) {
        rememberPlace();
        _pdfHit = hit;
        pdfGoTo(hit.page, false);
        showPdfHit();
      } else {
        jumpEpub(hit.cfi).then(function () {
          var range = _rendition && _rendition.getRange(hit.cfi);
          var view = range && _rendition.views().find({ index: new window.ePub.CFI(hit.cfi).spinePos });
          if (view) window.MFReaderText.flash(view.element, range, 0, 0);
        });
      }
      leavePanel();
    }
  };

  function setFont(delta) {
    // In a comic or PDF the same key zooms the page. There is no text to resize,
    // and "+ makes it bigger" is what the key means either way.
    if (_kind === "comic") { setComicZoom(delta); return; }
    if (_kind === "pdf") { stepPdfZoom(delta); return; }
    var size = delta === "reset"
      ? 100
      : Math.max(70, Math.min(220, parseInt(_prefs.reader_font, 10) + delta));
    savePref("reader_font", size);
    syncSheet();
    if (_kind === "epub") restyleEpub();
  }

  function setTheme(theme) {
    if (_kind === "comic") {
      _comicPrefs.theme = theme;
      comicSave("theme", theme);
    } else savePref("reader_theme", theme);
    applyTheme();
    syncSheet();
  }

  function setFace(face) {
    savePref("reader_face", face);
    if (_kind === "epub") restyleEpub();
    syncSheet();
  }

  function setLead(lead) {
    savePref("reader_lead", lead);
    if (_kind === "epub") restyleEpub();
    syncSheet();
  }

  function setWidth(width) {
    savePref("reader_width", width);
    layoutEpub();
    syncSheet();
  }

  function setPages(pages) {
    savePref("reader_pages", pages);
    layoutEpub();
    syncSheet();
  }

  function setPdfDark(on) {
    savePref("reader_pdf_dark", on);
    applyModeVisibility();
    syncSheet();
  }

  function setFlow(flow) {
    savePref("reader_flow", flow);
    if (_kind === "epub" && _rendition) {
      _rendition.flow(flow === "scrolled" ? "scrolled-doc" : "paginated");
      layoutEpub();
    }
    applyModeVisibility();
    syncSheet();
  }

  /** What the up and down keys and the wheel beside the page scroll, if anything. */
  function scroller() {
    if (_kind === "pdf") return $id("readerPdf");
    return _kind === "epub" && _prefs.reader_flow === "scrolled"
      ? $id("readerEpub").querySelector(".epub-container") : null;
  }

  function onKey(ev) {
    if (!_open) return;
    var target = ev.target, overlay = $id("readerOverlay");
    // A dialog that something else opened above the reader has its own keys.
    if (target.ownerDocument === document && target !== document.body && !overlay.contains(target)) return;
    if (_kind !== "comic" || ev.key === "Tab") wakeChrome();
    if ((ev.ctrlKey || ev.metaKey) && !ev.altKey && ev.key.toLowerCase() === "f" && _kind !== "comic") {
      ev.preventDefault();
      openSearch();
      return;
    }
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (ev.key === "Escape") {
      // Nothing else on the page may take the same key as its own.
      ev.preventDefault();
      ev.stopPropagation();
      if (window.MFReaderNotes.isOpen()) window.MFReaderNotes.close();
      else if (!$id("readerSheet").hidden) { toggleSheet(false); $id("readerSheetBtn").focus(); }
      else if (!$id("readerToc").hidden) toggleToc(false);
      else closeReader();
      return;
    }
    if (ev.key === "Tab") { keepFocus(ev, overlay); return; }
    if (target.tagName === "TEXTAREA" || target.isContentEditable ||
        (target.tagName === "INPUT" && target.type !== "range")) return;
    switch (ev.key) {
      case "ArrowRight": goRight(); break;
      case "ArrowLeft":  goLeft(); break;
      case "PageDown":   if (_kind === "comic") stepComic(1); else next(); break;
      case "PageUp":     if (_kind === "comic") stepComic(-1); else prev(); break;
      case "Home": case "End":
        if (_kind !== "comic" || !_comicCount) return;
        rememberPlace();
        comicGoToPart(ev.key === "Home" ? 0 : 1);
        break;
      case "ArrowDown": case "ArrowUp":
        if (target.type === "range") { if (ev.key === "ArrowDown") prev(); else next(); break; }
        if (_kind === "comic") { glide(ev.key === "ArrowDown" ? 120 : -120); break; }
        if (!scroller()) return;
        scroller().scrollTop += ev.key === "ArrowDown" ? 120 : -120;
        break;
      case " ": case "Spacebar":
        // Comic only. A PDF and a scrolled EPUB both scroll on space, and
        // taking that away to turn a page would be a regression in two
        // formats to gain a shortcut in one.
        if (_kind !== "comic") return;
        // Somebody walking the buttons with the keyboard presses them with it.
        if (target.matches("button:focus-visible")) return;
        if (_auto) toggleAuto(); else stepComic(ev.shiftKey ? -1 : 1);
        break;
      case "+": case "=": setFont(10); break;
      case "-": setFont(-10); break;
      case "b": case "B": toggleBookmark(); break;
      case "f": case "F": toggleFullscreen(); break;
      default: return;
    }
    ev.preventDefault();
  }

  /** Tab stays inside the reader; the page behind it is covered. */
  function keepFocus(ev, overlay) {
    if (!overlay.contains(ev.target)) return;
    var all = Array.prototype.filter.call(overlay.querySelectorAll("button, input, textarea, a[href]"),
      function (el) { return !el.disabled && el.offsetParent; });
    var first = all[0], last = all[all.length - 1];
    if (ev.shiftKey ? ev.target !== first && ev.target !== $id("readerShell") : ev.target !== last) return;
    ev.preventDefault();
    (ev.shiftKey ? last : first).focus();
  }

  // The async clipboard needs a secure context, and many instances run on
  // plain http in the home network.
  function copyText(text) {
    var done = function (ok) {
      showNote(ok ? tr("Kopiert", "Copied") : tr("Kopieren war nicht möglich.", "Copying was not possible."));
    };
    var fallback = function () {
      var field = document.createElement("textarea"), focused = document.activeElement;
      field.value = text;
      field.style.cssText = "position:fixed;top:0;opacity:0";
      $id("readerShell").appendChild(field);
      field.select();
      var ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { /* not allowed */ }
      field.remove();
      if (focused) focused.focus({ preventScroll: true });
      done(ok);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, fallback);
    } else fallback();
  }

  function toggleFullscreen() {
    var el = $id("readerOverlay");
    if (!el) return;
    if (!document.fullscreenElement) {
      if (el.requestFullscreen) el.requestFullscreen().catch(function () {});
      else if (el.webkitRequestFullscreen) el.webkitRequestFullscreen();
    } else if (document.exitFullscreen) {
      document.exitFullscreen().catch(function () {});
    }
  }

  // ---- open / close ----

  var _bound = false;
  var _opener = null;            // what had the focus before the reader took it
  var _turnLabels = {};          // the template's translated button names
  function bindOnce() {
    if (_bound) return;
    _bound = true;
    _turnLabels = { prev: $id("readerPrevBtn").getAttribute("aria-label"),
                    next: $id("readerNextBtn").getAttribute("aria-label"),
                    prevChapter: $id("readerPrevChapter").getAttribute("aria-label"),
                    nextChapter: $id("readerNextChapter").getAttribute("aria-label") };
    document.addEventListener("keydown", onKey, true);
    // A hidden tab may never come back (closed, or the app swiped away on a
    // phone), so the position is written now, by a request that outlives the
    // page (see postPosition).
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && _auto) setAuto(true);     // the screen lock was lost meanwhile
      if (document.visibilityState !== "hidden" || !_open) return;
      savePosition(true);
      window.MFReaderNotes.flush();
      _turn = null;               // time away is not reading time
    });

    var clicks = [
      ["readerClose", closeReader],
      ["readerPrev", goLeft], ["readerNext", goRight],
      ["readerPrevBtn", goLeft], ["readerNextBtn", goRight],
      ["readerPrevChapter", chapterLeft], ["readerNextChapter", chapterRight],
      ["readerAuto", toggleAuto],
      ["readerTocBtn", function () { toggleSheet(false); toggleToc(); }],
      ["readerSearchBtn", openSearch],
      ["readerBack", goBack],
      ["readerTocClose", function () { toggleToc(false); }],
      ["readerMarkBtn", toggleBookmark],
      ["readerSheetBtn", function () { leavePanel(); toggleSheet(); }],
      ["readerFullscreen", toggleFullscreen]
    ];
    clicks.forEach(function (pair) {
      var el = $id(pair[0]);
      if (el) el.addEventListener("click", function (ev) { ev.stopPropagation(); pair[1](); });
    });

    // Every segmented control in the settings sheet, wired from its data
    // attribute so adding an option is a line of HTML and nothing else.
    var groups = [
      ["#readerFont [data-font]", "data-font", setFace],
      ["#readerLead [data-lead]", "data-lead", setLead],
      ["#readerWidth [data-width]", "data-width", setWidth],
      ["#readerThemes [data-theme]", "data-theme", setTheme],
      ["#readerFlow [data-flow]", "data-flow", setFlow],
      ["#readerPages [data-pages]", "data-pages", setPages],
      ["#readerPdfDark [data-pdf-dark]", "data-pdf-dark", setPdfDark],
      ["[data-pdf-fit]", "data-pdf-fit", setPdfZoom],
      ["[data-pdf-zoom]", "data-pdf-zoom", function (raw) {
        stepPdfZoom(raw === "reset" ? "reset" : parseInt(raw, 10));
      }],
      ["#readerTabs [data-tab]", "data-tab", showTab]
    ];
    groups.forEach(function (g) {
      Array.prototype.forEach.call(document.querySelectorAll(g[0]), function (b) {
        b.addEventListener("click", function () { g[2](b.getAttribute(g[1])); });
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("#readerSize [data-size]"), function (b) {
      var raw = b.getAttribute("data-size");
      b.addEventListener("click", function () {
        setFont(raw === "reset" ? "reset" : parseInt(raw, 10));
      });
    });

    // The comic's own segmented controls, wired the same way as the ones above.
    var comicGroups = [
      ["#readerComicPages [data-comic-spread]", "data-comic-spread", setComicSpread],
      ["#readerComicDir [data-comic-dir]", "data-comic-dir", setComicDir],
      ["#readerComicCover [data-comic-cover]", "data-comic-cover", setComicCover],
      ["#readerComicFit [data-comic-fit]", "data-comic-fit", setComicFit],
      ["[data-strip-width]", "data-strip-width", function (raw) {
        setStripWidth(raw === "reset" ? "reset" : +raw);
      }],
      ["#readerPace [data-pace]", "data-pace", function (raw) { setPace(+raw); }]
    ];
    comicGroups.forEach(function (g) {
      Array.prototype.forEach.call(document.querySelectorAll(g[0]), function (b) {
        b.addEventListener("click", function () { g[2](b.getAttribute(g[1])); });
      });
    });
    Array.prototype.forEach.call(document.querySelectorAll("#readerComicZoom [data-comic-zoom]"),
      function (b) {
        var raw = b.getAttribute("data-comic-zoom");
        b.addEventListener("click", function () {
          setComicZoom(raw === "reset" ? "reset" : parseInt(raw, 10));
        });
      });

    var comicHost = $id("readerComic");
    // Clicking the left or right half of the page turns it, which is what a
    // mouse user expects from any comic reader.
    comicHost.addEventListener("click", onComicClick);
    comicHost.addEventListener("touchstart", onComicTouchStart, { passive: true });
    comicHost.addEventListener("touchmove", onComicTouchMove, { passive: true });
    comicHost.addEventListener("touchend", onComicTouchEnd, { passive: true });
    comicHost.addEventListener("scroll", onStripScroll, { passive: true });
    comicHost.addEventListener("wheel", onComicWheel, { passive: false });
    $id("readerChapters").addEventListener("click", onChapterListClick);
    // Rotating a phone or opening the panel can change how many pages fit.
    window.addEventListener("resize", onResize, { passive: true });
    window.addEventListener("orientationchange", onResize, { passive: true });

    var pdfHost = $id("readerPdf");
    pdfHost.addEventListener("wheel", onPdfWheel, { passive: false });
    pdfHost.addEventListener("touchstart", onPdfTouch, { passive: true });
    pdfHost.addEventListener("touchmove", onPdfTouch, { passive: false });
    pdfHost.addEventListener("touchend", onPdfTouch, { passive: true });
    pdfHost.addEventListener("click", onPdfClick);

    var line = $id("readerSeek");
    line.addEventListener("input", onSeekInput);
    line.addEventListener("change", onSeekDone);

    // Beside the column of a scrolled book the wheel scrolls it, too.
    $id("readerStage").addEventListener("wheel", function (ev) {
      var area = scroller();
      if (area && !area.contains(ev.target) && !ev.ctrlKey) area.scrollTop += ev.deltaY;
    }, { passive: true });

    $id("readerFullscreen").hidden = !(document.fullscreenEnabled || document.webkitFullscreenEnabled);

    window.MFReaderText.setupSearch(_search);
    window.MFReaderNotes.setup({
      rendition: function () { return _saveTimer ? _rendition : null; },
      title: function () { return _title; },
      toast: showNote,
      copy: copyText,
      go: function (cfi) { leavePanel(); return jumpEpub(cfi); },
      describe: function (contents, range) {
        var percent = _percent;
        if (locationsReady()) {
          percent = _book.locations.percentageFromCfi(contents.cfiFromRange(range).toString()) * 100;
        }
        return { chapter: chapterName(contents.sectionIndex, contents.document, range.startContainer),
                 percent: percent };
      }
    });

    var overlay = $id("readerOverlay");
    if (overlay) {
      overlay.addEventListener("click", function (ev) {
        // A click on the backdrop closes; a click anywhere inside first
        // dismisses an open panel, because that is what the reader means by
        // "somewhere else".
        if (ev.target === overlay) { closeReader(); return; }
        if (!ev.target.closest(".mfr-sheet, .mfr-pop, .mfr-toc, .mfr-foot, .mfr-head")) closePanels();
      });
      ["mousemove", "wheel"].forEach(function (evt) {
        overlay.addEventListener(evt, function () { if (_kind !== "comic") wakeChrome(); }, { passive: true });
      });
      overlay.addEventListener("pointerdown", function (ev) {
        // Over a comic a button that is used keeps the bars, and while there is
        // no page to tap on, any tap brings them.
        if (!_comicCount || ev.target.closest(".mfr-head, .mfr-foot")) wakeChrome();
      }, { passive: true });
      overlay.addEventListener("pointermove", onComicPointer, { passive: true });
    }
  }

  function reset() {
    stopSaveTimer();
    stopConvertPolling();
    if (_idleTimer) { clearTimeout(_idleTimer); _idleTimer = null; }
    window.MFReaderNotes.reset();
    window.MFReaderText.resetSearch();
    forgetPlace();
    _tocEntries = [];
    _tocAt = -1;
    _tocScanned = false;
    _turn = null; _turning = false;
    _seeking = false;
    $id("readerSeekLabel").hidden = true;
    $id("readerTimeLeft").textContent = "";
    _anchor = ""; _anchorHeld = false;
    clearTimeout(_pdfPaintTimer);
    _pdfFirst = null; _pdfHit = null; _pinch = null;
    _bookmarks = [];
    _chapterLabel = "";
    toggleSheet(false);
    _lastSaved = null;
    // Free the page bitmaps now rather than whenever the detached canvases are
    // collected -- the next book may be opened right away.
    Object.keys(_pdfRendering).forEach(cancelPdfRender);
    Object.keys(_pdfPainted).forEach(releasePdfCanvas);
    if (_rendition) { try { _rendition.destroy(); } catch (e) {} }
    if (_book) { try { _book.destroy(); } catch (e) {} }
    if (_pdf) { try { _pdf.destroy(); } catch (e) {} }
    _rendition = null; _book = null; _pdf = null;
    _pdfPage = 1; _pdfRendering = {}; _epubLocation = ""; _percent = 0;
    var pdfHost = $id("readerPdf");
    if (pdfHost) {
      pdfHost.removeEventListener("scroll", onPdfScroll);
      pdfHost.innerHTML = ""; pdfHost.hidden = true; pdfHost.scrollTop = 0;
    }
    var epubHost = $id("readerEpub");
    if (epubHost) { epubHost.innerHTML = ""; epubHost.hidden = true; }
    setAuto(false);
    endGlide();
    clearTimeout(_endTimer); _endTimer = null;
    clearTimeout(_stillTimer);
    $id("readerShell").classList.remove("is-still");
    _comicCount = 0; _comicPage = 0; _comicPath = ""; _comicSizes = [];
    _stripInto = 0; _stripGoal = null;
    Object.keys(_comicPreload).forEach(dropPreload);
    _comicTouch = null; _comicSwipeAt = 0;
    _comicRtl = false; _comicStrip = false; _onlineNear = {};
    if (_resizeTimer) { clearTimeout(_resizeTimer); _resizeTimer = null; }
    var comicHost = $id("readerComic");
    if (comicHost) {
      comicHost.innerHTML = ""; comicHost.hidden = true;
      comicHost.scrollTop = 0; comicHost.scrollLeft = 0;
    }
    var chapters = $id("readerChapters");
    if (chapters) chapters.innerHTML = "";
    renderBookmarks();
    syncMarkState();
    toggleToc(false);
    setStatus("");
  }

  /**
   * Open a book in the overlay.
   *   path     absolute path of the file, as the library reported it
   *   ext      "pdf" | "epub" | ... or "online", with a chapter URL as path
   *   title    shown in the header
   *   bookKey  grouping key -- the position is stored against this, not the
   *            file, so switching format keeps your place
   *   chapters optional [{path, ext, title, key, label}] in reading order: what
   *            comes after the last page and before the first. The server knows
   *            it for the comics of the library, see loadChapters().
   */
  window.openReader = function (path, ext, title, bookKey, chapters) {
    _comicPick = "";
    openBook(path, ext, title, bookKey, chapters, "");
  };

  function setTitle(title) {
    _title = title;
    var titleEl = $id("readerTitle");
    if (titleEl) titleEl.textContent = _title;
  }

  function openBook(path, ext, title, bookKey, chapters, entered) {
    ext = String(ext || "").toLowerCase().replace(/^\./, "");
    loadPrefs();
    bindOnce();
    _rolling = !!_auto && entered === "next";
    var rtl = _comicRtl, strip = _comicStrip;
    reset();
    // Most likely drawn like the chapter before. The file has the last word.
    if (entered) { _comicRtl = rtl; _comicStrip = strip; }

    _kind = ext === "pdf" ? "pdf"
      : (ext === "online" || COMIC_EXTS.indexOf(ext) !== -1 ? "comic" : "epub");
    _path = path;
    _online = ext === "online";
    _chapters = chapters || [];
    _entered = entered;
    _bookKey = bookKey || path;
    if (!_open) _opener = document.activeElement;
    _open = true;
    var seq = ++_openSeq;

    var overlay = $id("readerOverlay");
    overlay.style.display = "flex";
    $id("readerShell").focus({ preventScroll: true });
    document.body.classList.add("reader-open");
    setTitle(title || "");
    applyTheme();
    applyLayout();
    syncSheet();
    // Reading on from one chapter to the next does not call the controls.
    if (_kind !== "comic" || !entered || !$id("readerShell").classList.contains("is-idle")) wakeChrome();
    loadBookmarks();
    if (!_online && !_chapters.length && _bookKey.indexOf("comic|") === 0) loadChapters();
    if (_kind === "epub") window.MFReaderNotes.load(_bookKey);
    applyModeVisibility();
    updateProgressUi();          // not the page number of the book before

    if (_kind === "comic") {
      // The listing, the pages and the failure states all live behind the
      // comic API; nothing about a comic goes through /api/library/book/file
      // except the download link on a dead end.
      loadPosition(_bookKey).then(function (pos) {
        if (!_open || seq !== _openSeq) return;
        openComic(path, pos);
      });
      return;
    }

    if (CONVERTIBLE.indexOf(ext) !== -1) {
      // No browser renders Mobipocket. The server turns it into an EPUB once
      // and keeps it; until then the reader says what it is waiting for
      // instead of showing an empty frame.
      convertThenOpen(path, ext);
      return;
    }
    if (ext !== "pdf" && ext !== "epub") {
      setStatus(
        esc(tr("Dieses Format (" + ext.toUpperCase() + ") lässt sich nicht öffnen.",
               "This format (" + ext.toUpperCase() + ") cannot be opened.")) +
        ' <a class="mfr-download" href="/api/library/book/file?path=' + encodeURIComponent(path) +
        '" download>' + esc(tr("Herunterladen", "Download")) + "</a>",
        true);
      return;
    }

    var url = "/api/library/book/file?path=" + encodeURIComponent(path);
    // Start fetching the viewer library now, in parallel with the saved
    // position; openPdf/openEpub only wait for what is still missing.
    if (typeof window.mfLoadLib === "function") {
      window.mfLoadLib(_kind === "pdf" ? "pdf" : "epub").catch(function () {});
    }
    loadPosition(_bookKey).then(function (pos) {
      if (!_open || seq !== _openSeq) return;
      if (_kind === "pdf") openPdf(url, Math.floor(startPageFrom(pos)));
      else openEpub(url, pos);
    });
  }

  // ---- MOBI / AZW3 / AZW: convert on the server, then read the EPUB ----

  var CONVERT_POLL_MS = 1200;
  var CONVERT_MAX_WAIT_MS = 180000;   // a 12 MB AZW3 takes under a second; this is the give-up line
  var _convertTimer = null;

  function stopConvertPolling() {
    if (_convertTimer) { clearTimeout(_convertTimer); _convertTimer = null; }
  }

  function convertThenOpen(path, ext) {
    var started = Date.now();
    var seq = _openSeq;
    // The converted book opens in epub.js -- fetch it while the server works.
    if (typeof window.mfLoadLib === "function") window.mfLoadLib("epub").catch(function () {});
    setStatus(
      '<div class="mfr-spinner"></div>' +
      esc(tr(ext.toUpperCase() + " wird für den Reader vorbereitet…",
             "Preparing the " + ext.toUpperCase() + " for the reader…")) +
      '<div class="mfr-status-note">' +
      esc(tr("Das passiert nur beim ersten Öffnen.", "This happens only the first time.")) +
      "</div>");

    function fail(reason) {
      var why;
      if (reason === "drm") {
        // Not a defect on our side: the file is encrypted, so there is nothing
        // to retry. Say so plainly instead of "conversion failed".
        why = tr("Diese Datei ist DRM-geschützt (z. B. ein Kindle-Kauf) und kann nicht für den Reader umgewandelt werden.",
                 "This file is DRM-protected (e.g. a Kindle purchase) and cannot be converted for the reader.");
      } else if (reason === "too_large") {
        why = tr("Die Datei ist zu groß für die Umwandlung.", "The file is too large to convert.");
      } else {
        why = tr("Die Datei konnte nicht umgewandelt werden.", "The file could not be converted.");
      }
      setStatus(esc(why) +
        ' <a class="mfr-download" href="/api/library/book/file?path=' + encodeURIComponent(path) +
        '" download>' + esc(tr("Herunterladen", "Download")) + "</a>", true);
    }

    function poll() {
      if (!_open || seq !== _openSeq) return;
      fetch("/api/library/book/convert?path=" + encodeURIComponent(path))
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (!_open || seq !== _openSeq) return;
          if (res.ready && res.key) {
            _kind = "epub";
            loadPosition(_bookKey).then(function (pos) {
              if (!_open || seq !== _openSeq) return;
              openEpub("/api/library/book/converted/" + encodeURIComponent(res.key) + ".epub",
                       pos);
            });
            return;
          }
          if (res.failed) { fail(res.reason); return; }
          if (Date.now() - started > CONVERT_MAX_WAIT_MS) {
            fail("timeout");
            return;
          }
          _convertTimer = setTimeout(poll, CONVERT_POLL_MS);
        })
        .catch(function () { if (_open && seq === _openSeq) fail("network"); });
    }
    poll();
  }

  window.closeReader = function () {
    if (!_open || !window.MFReaderNotes.release(window.closeReader)) return;
    savePosition();
    _open = false;
    reset();
    var overlay = $id("readerOverlay");
    if (overlay) overlay.style.display = "none";
    var shell = $id("readerShell");
    if (shell) shell.classList.remove("is-idle");
    document.body.classList.remove("reader-open");
    if (_opener && _opener.isConnected) _opener.focus({ preventScroll: true });
    _opener = null;
    if (document.fullscreenElement && document.exitFullscreen) {
      document.exitFullscreen().catch(function () {});
    }
  };

  // Namespaced surface for modules, mirroring window.MFPlayer.
  window.MFReader = {
    open: function (o) { window.openReader(o.path, o.ext, o.title, o.bookKey, o.chapters); },
    close: function () { window.closeReader(); },
    isOpen: function () { return _open; },
    // Everything a module needs to say "you are on page 40 of Dune" without
    // reaching into the reader's internals.
    getState: function () {
      return {
        open: _open, kind: _kind, bookKey: _bookKey, title: _title,
        location: currentLocation(), percent: _percent, chapter: _chapterLabel
      };
    },
    bookmarks: function () { return _bookmarks.slice(); },
    toggleBookmark: function () { toggleBookmark(); }
  };
})();
