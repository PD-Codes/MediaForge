// Homepage Dev Info banners -- closing one marks the post as read.
// app.py's index() renders unread posts only, so a closed banner stays away for
// this account on every device, exactly like one marked as read on the Dev
// Infos page.

(function devInfoWarningBanners() {
  const container = document.getElementById("devinfoWarningBanners");
  if (!container) return; // nothing to announce on this page load

  function dismiss(banner) {
    // Bodiless POST, see devinfo_important.js's markRead().
    fetch("/api/devinfos/" + encodeURIComponent(banner.dataset.devinfoId) + "/read", { method: "POST" })
      .then(function () { if (typeof updateDevInfoBadge === "function") updateDevInfoBadge(); })
      .catch(function () { /* offline -- it is back on the next visit */ });
    banner.remove();
    // An empty wrapper keeps its padding, which stayed behind as a blank strip
    // above the search bar.
    if (!container.childElementCount) container.remove();
  }

  // Closed in this browser before the read state moved to the account. The list
  // stays where it is: every account in this browser used to share it.
  let old = [];
  try {
    old = [].concat(JSON.parse(localStorage.getItem("mediaforge_dismissed_devinfo_warnings")) || []);
  } catch (e) { /* no localStorage, or not our JSON */ }

  container.querySelectorAll(".devinfo-warning-banner").forEach(function (banner) {
    if (old.includes(banner.dataset.devinfoId)) { dismiss(banner); return; }
    banner.querySelector(".devinfo-warning-dismiss")
      .addEventListener("click", function () { dismiss(banner); });
  });
})();
