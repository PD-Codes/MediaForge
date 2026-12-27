// Dev Info "important" modal -- home page only.
//
// index.html renders the overlay (hidden) whenever app.py's index() found at
// least one *unread* Dev Info post of type "important". This script reveals it,
// keeps it non-dismissible, and on confirm marks every post it showed as read
// before sending the user to the Dev Infos page to read the whole thing.
//
// The only way past it is the confirm button: no close button, no Escape, no
// click on the backdrop.

(function devInfoImportantModal() {
  const overlay = document.getElementById("devinfoImportantOverlay");
  if (!overlay) return; // no unread important post on this load

  const confirmBtn = document.getElementById("devinfoImportantConfirm");
  if (!confirmBtn) return;

  const devinfosUrl = overlay.getAttribute("data-devinfos-url") || "/devinfos";
  const text = overlay.querySelector(".devinfo-important-scroll");

  // Every post the dialog is showing -- confirming acknowledges all of them,
  // which is why they are shown together in one dialog rather than queued.
  const postIds = Array.prototype.map
    .call(overlay.querySelectorAll(".devinfo-important-post"), function (el) {
      return el.getAttribute("data-devinfo-id");
    })
    .filter(function (id) { return id; });

  // ---- show ---------------------------------------------------------------
  const previousFocus = document.activeElement;
  overlay.hidden = false;
  document.body.classList.add("modal-open");
  // The text, not the button: arrow keys and PageDown scroll a long notice at
  // once, and an Enter meant for the search field cannot confirm it unread.
  text.focus({ preventScroll: true });
  text.style.outline = "none"; // no frame around it until the keyboard is used

  // ---- keep focus inside --------------------------------------------------
  // Text, its links and the button; Tab wraps around at both ends.
  // Escape is swallowed on purpose: there is no dismiss path, and letting Esc
  // close the overlay while the post stays unread would leave the page in a
  // state the server still considers unacknowledged.
  function onKeydown(e) {
    text.style.outline = "";
    if (e.key === "Tab") {
      const stops = overlay.querySelectorAll('[tabindex="0"], a[href], button:not([disabled])');
      const edge = e.shiftKey ? stops[0] : stops[stops.length - 1];
      if (document.activeElement === edge || !overlay.contains(document.activeElement)) {
        e.preventDefault();
        (e.shiftKey ? stops[stops.length - 1] : stops[0]).focus();
      }
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
    }
  }
  document.addEventListener("keydown", onKeydown, true);

  function close() {
    document.removeEventListener("keydown", onKeydown, true);
    overlay.hidden = true;
    document.body.classList.remove("modal-open");
    if (previousFocus && typeof previousFocus.focus === "function") {
      try { previousFocus.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
    }
  }

  // ---- confirm ------------------------------------------------------------
  // Bodiless POST with no Content-Type, exactly like devinfos.js's mark-as-read
  // button: app.py's CSRF guard allows those and rejects anything cross-site
  // via Sec-Fetch-Site, so no token plumbing is needed here.
  function markRead(id) {
    return fetch("/api/devinfos/" + encodeURIComponent(id) + "/read", { method: "POST" })
      .catch(function () { /* offline/transient -- see below */ });
  }

  confirmBtn.addEventListener("click", function () {
    if (confirmBtn.disabled) return;
    confirmBtn.disabled = true;

    // Navigate once every mark-as-read call has settled, successfully or not.
    // A failed call is not worth blocking on: the user still gets to the Dev
    // Infos page, the post simply stays unread and the modal returns on the
    // next home page load -- which is the correct outcome for "we could not
    // record that you saw this".
    Promise.all(postIds.map(markRead)).then(function () {
      if (typeof updateDevInfoBadge === "function") {
        // Best-effort: keeps the sidebar badge honest if the navigation below
        // is slow or gets cancelled.
        try { updateDevInfoBadge(); } catch (e) { /* ignore */ }
      }
      close();
      window.location.href = devinfosUrl;
    });
  });

  // Clicks on the backdrop do nothing on purpose (no handler) -- an accidental
  // click next to the dialog must not count as having read a critical notice.
})();
