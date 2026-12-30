# =============================================================================
#  NOTICE - SEPARATELY LICENSED COMPONENT - *** NOT COVERED BY THE GPL ***
# =============================================================================
#
#  This file - the "MediaForge Captcha Solver" - is NOT part of the
#  GPL-3.0-or-later licensed portion of MediaForge.
#
#      Copyright (c) 2026 PD-Codes Team. ALL RIGHTS RESERVED.
#
#  It is proprietary work of the PD-Codes Team and is licensed SEPARATELY
#  from the rest of this repository. The full terms are in the file
#  LICENSE-CAPTCHA in the repository root.
#
#  In short:
#
#    * NO permission is granted to use, copy, modify, merge, publish,
#      distribute, sublicense, sell, reverse engineer, or create derivative
#      works of this file - or of any part of it - outside of MediaForge
#      itself.
#    * The GPL grants that cover the rest of MediaForge do NOT extend to
#      this file. Receiving or redistributing MediaForge transfers no rights
#      whatsoever to this component.
#    * Integration into any other project - open source, private, or
#      commercial - is permitted ONLY with prior WRITTEN permission from the
#      PD-Codes Team, or when carried out by the PD-Codes Team itself.
#    * This includes automated reuse: training, extraction, or porting of
#      this file by machine-learning systems or code-generation tools.
#
#  Permission requests: open an issue at
#  https://github.com/PD-Codes/MediaForge or ask on the MediaForge Discord.
#
#  Removing, altering, or obscuring this notice grants no rights and is
#  itself a violation of these terms.
#
# =============================================================================

"""Cloudflare Turnstile / CAPTCHA solving via a real (patchright) browser.

Streaming sites fronted by Cloudflare (s.to, aniworld.to, filmpalast.to, ...)
occasionally serve a Turnstile challenge instead of the requested page. This
module opens a hardened, fingerprint-resistant Chromium context to solve it:

  - is_captcha_page(): cheap HTML/status-code sniff, called by extractors
    (e.g. mediaforge.extractors.provider.voe) before falling back to a
    browser-based solve.
  - solve_captcha(): generic solver for a standalone CAPTCHA page. Runs
    headed in CLI mode, or streams screenshots/accepts clicks from the Web UI
    when a queue_id is set (interactive mode).
  - solve_sto_modal(): s.to-specific flow that clicks a provider's play
    button to trigger its in-page Turnstile modal, then extracts the
    resulting player-iframe URL (e.g. voe.sx/e/...).
  - verify_aniworld_player(): the same player gate on aniworld.to. Starts
    the host button for one provider/language, passes the verification
    modal and returns the hoster URL the player-iframe loads afterwards.

Also implements ad-overlay removal, network ad-blocking during the solve,
and fingerprint hardening (WebGL renderer spoof, persistent profile) to keep
Cloudflare's bot score low.
"""

import threading as _threading
import queue as _queue_module
import time as _time
import random as _random

# Threading-local: set queue_id from the web worker to enable interactive mode.
# `cancel_event` is set alongside it (a threading.Event owned by the queue
# worker / routes.queue's cancel endpoint). Every solve loop below polls it, so
# cancelling a download also tears the browser down instead of leaving
# patchright grinding away at a captcha nobody is waiting for any more.
_local = _threading.local()

# Active captcha sessions keyed by queue_id (int).
# Used by: mediaforge.web.routes.captcha (polls status, forwards user clicks
# from the Web UI) and mediaforge.web.routes.settings (busy check).
_active_sessions = {}
_active_sessions_lock = _threading.Lock()


class CaptchaCancelled(Exception):
    """Raised inside a solve loop when the owning download was cancelled.

    Never surfaces to callers: both public solvers translate it into
    ``RuntimeError("Download cancelled")``, the string the queue worker and
    models.common.common already treat as "user aborted", so a cancel during a
    captcha behaves exactly like a cancel during the yt-dlp phase.
    """


def set_cancel_event(event) -> None:
    """Bind a threading.Event to THIS thread's captcha solves.

    Called by the queue worker (and available to modules that run their own
    download threads) right before an operation that may open the captcha
    browser. Thread-local on purpose: the solver runs in the same thread that
    set it, so no cross-thread registry and no lock is needed.
    """
    _local.cancel_event = event


def clear_cancel_event() -> None:
    """Drop this thread's cancel event again (mirror of set_cancel_event)."""
    _local.cancel_event = None


def cancel_requested() -> bool:
    """True when the download owning this thread's solve has been cancelled."""
    event = getattr(_local, "cancel_event", None)
    return event is not None and event.is_set()


def _raise_if_cancelled(handle=None) -> None:
    """Abort the current solve if the owning download was cancelled.

    Closes the browser handle first: the ``with sync_playwright()`` block would
    tear the driver down on the way out anyway, but doing it explicitly means
    the Chromium process is gone before the exception unwinds through the
    telemetry/notification code above it.
    """
    if not cancel_requested():
        return
    if handle is not None:
        try:
            handle.close()
        except Exception:
            pass
    raise CaptchaCancelled()

# Optional hooks set by mediaforge.web.app to avoid circular imports
_on_captcha_start = None  # callable(queue_id: int, url: str)
_on_captcha_end = None    # callable(queue_id: int)


# Serialise concurrent solve attempts
_captcha_lock = _threading.Lock()

# ---------------------------------------------------------------------------
# Ad-overlay defence
# ---------------------------------------------------------------------------

# Known video-provider netlocs — new browser tabs on these domains are the
# actual player; any other new tab is treated as an ad and closed immediately.
_KNOWN_PROVIDER_NETLOCS = {
    "voe.sx",
    "vidoza.net", "vidoza.to",
    "streamtape.com", "streamtape.to",
    "doodstream.com", "dood.to", "dood.watch",
    "filemoon.sx", "filemoon.to",
    "vidmoly.to", "vidmoly.net", "vidmoly.biz",
    "luluvdo.com",
    "vidara.to",
    "veev.to",
}

# JavaScript that removes transparent full-viewport overlay <a> elements.
# s.to sometimes injects an invisible <a target="_blank"> that covers the
# entire page so that any click opens an ad tab.
_REMOVE_AD_OVERLAYS_JS = """
() => {
  try {
    document.querySelectorAll('a').forEach(el => {
      const r  = el.getBoundingClientRect();
      const cs = window.getComputedStyle(el);
      const bigEnough  = r.width  > window.innerWidth  * 0.4
                      && r.height > window.innerHeight * 0.4;
      const invisible  = parseFloat(cs.opacity) < 0.05
                      || cs.visibility === 'hidden'
                      || cs.pointerEvents === 'none';
      const positioned = cs.position === 'fixed' || cs.position === 'absolute';
      if (bigEnough && positioned && (invisible || el.getAttribute('target') === '_blank')) {
        el.remove();
      }
    });
  } catch(e) {}
}
"""


def _remove_ad_overlays(page) -> None:
    """Remove invisible full-page ad-overlay <a> elements before clicking."""
    if _env_flag("MEDIAFORGE_CAPTCHA_NO_OVERLAY_REMOVAL"):
        return
    try:
        page.evaluate(_REMOVE_AD_OVERLAYS_JS)
    except Exception:
        pass


def _is_known_provider_url(url: str) -> bool:
    """Return True when *url* belongs to a known video-provider domain."""
    try:
        from urllib.parse import urlparse as _up
        # removeprefix, not lstrip: lstrip("www.") strips any run of the
        # characters "w" and "." -- "wvoe.sx" became "voe.sx" and was trusted.
        netloc = _up(url).netloc.lower().removeprefix("www.")
        return any(netloc == p or netloc.endswith("." + p) for p in _KNOWN_PROVIDER_NETLOCS)
    except Exception:
        return False


def _is_captcha_infra_url(url: str) -> bool:
    """True for Cloudflare / Turnstile / captcha iframe URLs.

    These must never be mistaken for the provider result: after the modal is
    submitted the Turnstile iframe (challenges.cloudflare.com/...) is still on
    the page, and the foreign-iframe detection would otherwise grab it and hand
    it to the VOE extractor (→ 403, "Keine VOE-Videoquelle gefunden").
    """
    u = (url or "").lower()
    return ("challenges.cloudflare.com" in u
            or "cdn-cgi/challenge-platform" in u
            or "/turnstile/" in u
            or "hcaptcha.com" in u
            or "recaptcha" in u)


# JavaScript injected at document start: a MutationObserver that continuously
# removes full-page overlay <a> elements, so an ad overlay injected *after* our
# one-off cleanup still can't hijack a click.
_AD_OVERLAY_OBSERVER_JS = """
(() => {
  const clean = () => {
    try {
      document.querySelectorAll('a').forEach(el => {
        const r  = el.getBoundingClientRect();
        const cs = window.getComputedStyle(el);
        const bigEnough  = r.width  > window.innerWidth  * 0.4
                        && r.height > window.innerHeight * 0.4;
        const invisible  = parseFloat(cs.opacity) < 0.05
                        || cs.visibility === 'hidden'
                        || cs.pointerEvents === 'none';
        const positioned = cs.position === 'fixed' || cs.position === 'absolute';
        if (bigEnough && positioned && (invisible || el.getAttribute('target') === '_blank')) {
          el.remove();
        }
      });
    } catch (e) {}
  };
  const start = () => {
    clean();
    try {
      const obs = new MutationObserver(() => clean());
      obs.observe(document.documentElement || document, {childList: true, subtree: true});
    } catch (e) {}
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
"""

# Third-party hosts that must stay reachable during captcha solving: Cloudflare
# (Turnstile), common safe CDNs and hCaptcha/reCAPTCHA fallback infrastructure.
_AD_SAFE_HOST_SUFFIXES = (
    "cloudflare.com",
    "cloudflareinsights.com",
    "jsdelivr.net",
    "unpkg.com",
    "googleapis.com",
    "gstatic.com",
    "google.com",
    "hcaptcha.com",
    "recaptcha.net",
    "s.to",
    "serienstream.to",
    "aniworld.to",
    "filmpalast.to",
    # The rest of the source sites. megakino.to and hanime.tv were missing
    # here from the start -- _ad_host_allowed() lets the page's OWN host
    # through unconditionally, so the omission only bit when one of these
    # sites pulled an asset from a sibling domain during a captcha solve, at
    # which point it was aborted as if it were an ad. Listed now so every
    # source is treated the same way.
    # MegaKino is absent on purpose: its domain rotates and can only come from
    # mirrors.all_hosts(), which _site_host_suffixes() below merges in.
    "hanime.tv",
    "filmo.to",
    "9anime.or.at",
    "aniwaves.ru",
)


def _site_host_suffixes():
    """The static list above plus every host currently in the mirror registry.

    Needed because a source's domain is not necessarily one of the shipped
    ones: MegaKino's rotates (megakino16.com today, see domain_resolver.py) and
    a user or third-party module can add mirrors of their own under Settings.
    Those hosts are the *sources themselves*, so an asset one of them pulls
    from a sibling domain must not be aborted as an ad.
    """
    try:
        from ..mirrors import all_hosts
        extra = all_hosts()
    except Exception:  # pragma: no cover - defensive
        extra = ()
    return tuple(dict.fromkeys(_AD_SAFE_HOST_SUFFIXES + tuple(extra)))


def _is_sto_url(url: str) -> bool:
    """True when *url* is still on s.to -- any of its mirrors, not just the
    episode's own host (the /r redirect may answer from serienstream.to or the
    bare-IP mirror). Host-less URLs (about:blank, data:) count as home too."""
    from urllib.parse import urlparse as _up
    from ..mirrors import site_for_url
    return not _up(url).netloc or site_for_url(url) == "sto"


def _ad_host_allowed(host: str, home_netloc: str) -> bool:
    """True when *host* may load during captcha solving (i.e. is not an ad)."""
    if not host:
        return True
    home = home_netloc.lower()
    if home.startswith("www."):
        home = home[4:]
    if host == home or host.endswith("." + home):
        return True
    if _is_known_provider_url("https://" + host):
        return True
    return any(host == s or host.endswith("." + s) for s in _site_host_suffixes())


def _install_network_adblock(context, home_netloc: str, weiter_event=None) -> None:
    """Register a network route handler that aborts requests to third-party (ad)
    hosts — popunders, ad iframes and their scripts never load.  s.to, Cloudflare
    Turnstile and known providers stay reachable.  Once the Turnstile form has
    been submitted, third-party navigations/frames are allowed again so the
    provider result (which may sit on an unpredictable alias domain) can still be
    captured.
    """
    from urllib.parse import urlparse as _up

    def _route(route):
        try:
            req = route.request
            host = _up(req.url).netloc.lower()
            if host.startswith("www."):
                host = host[4:]
            if _ad_host_allowed(host, home_netloc):
                route.continue_()
                return
            rtype = req.resource_type
            # After submit the provider result may navigate to an unknown alias
            # domain — allow its top-level navigation / iframe so we can read it.
            if (weiter_event is not None and weiter_event.is_set()
                    and rtype in ("document", "sub_frame")):
                route.continue_()
                return
            if rtype in ("document", "sub_frame", "script", "xhr",
                         "fetch", "media", "websocket"):
                if _env_flag("MEDIAFORGE_CAPTCHA_DEBUG_LOG"):
                    try:
                        from ..logger import get_logger
                        get_logger(__name__).warning(
                            f"[captcha adblock] aborted {rtype} {req.url}"
                        )
                    except Exception:
                        pass
                route.abort()
                return
            route.continue_()
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass

    try:
        context.route("**/*", _route)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Fingerprint hardening
# ---------------------------------------------------------------------------

# WebGL renderer spoof.  Under Xvfb (Docker) Chromium reports a SwiftShader
# renderer ("ANGLE (Google, SwiftShader ...)") — one of the strongest bot
# signals Turnstile evaluates.  This replaces only the UNMASKED vendor/renderer
# strings with a plausible *Linux* Intel/Mesa GPU, keeping the function looking
# native.  Enabled by default in Docker only (see _webgl_spoof_enabled); on a
# real desktop GPU it stays off so we don't fake a worse fingerprint.
_WEBGL_SPOOF_JS = """
(() => {
  const VENDOR   = 'Google Inc. (Intel)';
  const RENDERER = 'ANGLE (Intel, Mesa Intel(R) UHD Graphics (CML GT2), OpenGL 4.6 (Core Profile) Mesa 23.2.1)';
  const patch = (proto) => {
    if (!proto || !proto.getParameter || proto.getParameter.__aniworld) return;
    const orig = proto.getParameter;
    const wrapped = function (p) {
      if (p === 37445) return VENDOR;    // UNMASKED_VENDOR_WEBGL
      if (p === 37446) return RENDERER;  // UNMASKED_RENDERER_WEBGL
      return orig.apply(this, arguments);
    };
    try {
      wrapped.toString = orig.toString.bind(orig);
      Object.defineProperty(wrapped, 'name', {value: 'getParameter', configurable: true});
    } catch (e) {}
    wrapped.__aniworld = true;
    proto.getParameter = wrapped;
  };
  try { patch(self.WebGLRenderingContext && WebGLRenderingContext.prototype); } catch (e) {}
  try { patch(self.WebGL2RenderingContext && WebGL2RenderingContext.prototype); } catch (e) {}
})();
"""


def _in_docker() -> bool:
    import os
    return os.path.exists("/.dockerenv") or os.environ.get("MEDIAFORGE_DOCKER") == "1"


def _webgl_spoof_enabled() -> bool:
    """WebGL renderer spoof — OFF by default.

    Spoofing only the renderer *string* while the actual rendering stays
    SwiftShader produces an inconsistent fingerprint: getShaderPrecisionFormat,
    the MAX_* parameters, the supported extensions and the canvas/WebGL render
    hash all still report SwiftShader.  Cloudflare is trained on exactly that
    inconsistency, so a string that says "Intel" on top of SwiftShader is a
    *stronger* bot signal than an honest SwiftShader string.  Enable only to
    A/B test with MEDIAFORGE_SPOOF_WEBGL=1; the real fix is a GPU or Mesa llvmpipe.
    """
    import os
    return os.environ.get("MEDIAFORGE_SPOOF_WEBGL", "0") == "1"


def _persistent_profile_enabled() -> bool:
    """Persistent Chromium profile.

    Default: ON only inside Docker (a clean, volume-mounted profile keeps
    cf_clearance warm).  On a real desktop a stale/flagged profile causes
    *persistent* "verification failed" loops, so a fresh context is used each
    time.  Force with MEDIAFORGE_PERSISTENT_PROFILE=1, disable with
    MEDIAFORGE_NO_PERSISTENT_PROFILE=1.
    """
    import os
    if os.environ.get("MEDIAFORGE_NO_PERSISTENT_PROFILE", "0") == "1":
        return False
    if os.environ.get("MEDIAFORGE_PERSISTENT_PROFILE") == "1":
        return True
    return _in_docker()


_PROFILE_DIR_CACHE = None
_PROFILE_LOCK = _threading.Lock()


def _resolve_profile_dir() -> str:
    """Directory for the persistent Chromium profile.  Defaults to
    ~/.mediaforge/browser-profile (a mounted volume in the Docker setup, so the
    fingerprint and cf_clearance survive container restarts)."""
    global _PROFILE_DIR_CACHE
    if _PROFILE_DIR_CACHE:
        return _PROFILE_DIR_CACHE
    import os
    import tempfile
    candidate = os.environ.get("MEDIAFORGE_BROWSER_PROFILE")
    if not candidate:
        candidate = os.path.join(os.path.expanduser("~"), ".mediaforge", "browser-profile")
    try:
        os.makedirs(candidate, exist_ok=True)
        _PROFILE_DIR_CACHE = candidate
    except Exception:
        _PROFILE_DIR_CACHE = tempfile.mkdtemp(prefix="mediaforge-bp-")
    return _PROFILE_DIR_CACHE


def _stealth_context_kwargs() -> dict:
    kw = dict(ignore_https_errors=True)
    if _in_docker():
        # Under Xvfb a headed window renders at full size regardless of its
        # (off-screen) position, so no_viewport gives a correct render area and
        # click coordinates that match what Playwright measures.  The container
        # is otherwise UTC / C-locale, so give it a realistic identity here.
        kw["no_viewport"] = True
        kw["locale"] = "de-DE"
        kw["timezone_id"] = "Europe/Berlin"
    else:
        # Real desktop: do NOT force locale/timezone — the machine already has
        # consistent, real ones, and overriding them can contradict other
        # signals and trip Cloudflare.  Fixed viewport matching the window so an
        # off-screen WebUI window still renders (no_viewport would be degenerate
        # off-screen on Windows).
        kw["viewport"] = {"width": 1920, "height": 1080}
    return kw


def _stealth_launch_args(offscreen: bool, experimental_gl: bool = True) -> list:
    # --disable-dev-shm-usage: the default 64 MB /dev/shm in Docker is too small,
    #   so the Chromium renderer crashes on larger pages — which shows up as a
    #   captcha that won't render, a blank popup or random scrolling.  Harmless
    #   outside Docker.
    args = [
        "--window-size=1920,1080",
        "--lang=de-DE,de",
        "--disable-dev-shm-usage",
        # Keep the renderer running at full speed even when the window is
        # off-screen / not focused / considered "occluded".  Chromium otherwise
        # throttles background & occluded windows: requestAnimationFrame and
        # timers slow to a crawl, which makes Cloudflare Turnstile's challenge
        # (it relies on rAF + precise timers) hang or fail verification.  This
        # is the primary reason auto-solving fails under Xvfb/Docker, where the
        # solve window is never the foreground window.  None of these flags are
        # observable from page JavaScript, so they add no bot fingerprint.
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        "--disable-features=CalculateNativeWinOcclusion",
    ]
    # Route the captcha browser's DNS through the same resolver as the rest of
    # the app.  Chromium is a separate process and does NOT inherit Python's
    # patched socket.getaddrinfo, so without this it would resolve s.to /
    # cloudflare via the OS/ISP DNS instead of the project-configured DoH.
    try:
        from ..config import chromium_dns_args
        args.extend(chromium_dns_args())
    except Exception:
        pass
    if _in_docker():
        # Chromium refuses to build its sandbox when running as root in a
        # capability-stripped container; --no-sandbox is the standard Docker
        # workaround and is NOT observable from the page (no JS fingerprint).
        args.append("--no-sandbox")
    if experimental_gl and _in_docker() and not _env_flag("MEDIAFORGE_NO_LLVMPIPE"):
        # No GPU on a NAS/container: by default Chromium renders WebGL with its
        # bundled SwiftShader, whose "ANGLE (Google, SwiftShader ...)" renderer
        # string is one of Turnstile's strongest bot signals.  Routing ANGLE
        # through the system GL driver makes it use Mesa's llvmpipe instead
        # (still CPU-only, but a common, internally-consistent renderer that
        # real Linux servers/VMs report) -- a far weaker signal.  Requires the
        # Mesa software DRI driver in the image (libgl1-mesa-dri) plus
        # LIBGL_ALWAYS_SOFTWARE=1 / GALLIUM_DRIVER=llvmpipe (set in the
        # Dockerfile).  Kill-switch: MEDIAFORGE_NO_LLVMPIPE=1 reverts to the
        # previous SwiftShader behaviour if llvmpipe misbehaves on a given host.
        args += [
            "--use-gl=angle",
            "--use-angle=gl",
            "--ignore-gpu-blocklist",
        ]
    if offscreen and not _in_docker():
        # Real desktop (Windows / Linux with a physical display): push the
        # window far off-screen so a background/queue solve doesn't pop a
        # visible window in the user's face.
        #
        # -1920,0 (a "plausible second monitor" position) was tried here to
        # avoid the impossible screenX/screenY of a huge sentinel value, but
        # on a single-monitor machine Windows' own window manager detects
        # that position as unreachable and snaps the window back onto the
        # visible screen at full size — the opposite of hidden. Back to a
        # value large enough that Windows never "corrects" it.
        #
        # NOT applied under Docker/Xvfb: there the display is a virtual
        # framebuffer nobody sees, so hiding is pointless -- and a window pushed
        # entirely outside the 1920x1080 Xvfb screen has no valid on-screen
        # backing area, which starves the renderer and the streamed screenshot.
        # Leaving it at the default (on-screen, 0,0) keeps a valid render
        # surface; the anti-occlusion flags above keep it painting regardless.
        args.insert(0, "--window-position=-32000,-32000")
    return args


def _network_adblock_enabled() -> bool:
    """Network ad-blocking is on by default; kill-switch via MEDIAFORGE_NO_ADBLOCK=1
    (use it to rule the ad-blocker out when the captcha won't load)."""
    import os
    return os.environ.get("MEDIAFORGE_NO_ADBLOCK", "0") != "1"


def _env_flag(name: str) -> bool:
    """True when the given environment variable is set to "1"."""
    import os
    return os.environ.get(name, "0") == "1"


def _classify_browser_error(exc) -> str:
    """Map a browser launch/solve exception to a short, PII-free reason code for
    telemetry.

    The raw patchright error message embeds the full Chromium launch command,
    which includes the --host-resolver-rules MAP list (i.e. the provider domains,
    some adult) and absolute file paths.  None of that may be sent, so this
    extracts only a coarse, non-identifying reason.  It lets a wild
    TargetClosedError -- otherwise indistinguishable -- be diagnosed from the
    telemetry alone: a missing system library, no X display, a read-only
    filesystem, an unsupported CPU, etc.
    """
    import re
    msg = str(exc or "")
    low = msg.lower()
    m = re.search(r"error while loading shared libraries:\s*([\w.+-]+\.so[\w.]*)", msg)
    if m:
        return "missing_lib:" + m.group(1)
    if ("cannot open display" in low or "missing x server" in low
            or "no protocol specified" in low or "unable to open x display" in low):
        return "no_display"
    if "read-only file system" in low or "readonly file system" in low:
        return "readonly_fs"
    if "no space left" in low:
        return "no_space"
    if "illegal instruction" in low or "sigill" in low:
        return "illegal_instruction"
    if "out of memory" in low or "cannot allocate memory" in low:
        return "out_of_memory"
    if "executable doesn" in low or "playwright install" in low:
        return "browser_not_installed"
    if "has been closed" in low or "targetclosed" in low:
        return "target_closed"
    if "timeout" in low:
        return "timeout"
    return "launch_failed"


def _focus_page(page) -> None:
    """Bring the solving page/window to the front before interacting with it
    — but ONLY in visible/manual mode.

    Cloudflare Turnstile's risk engine treats an unfocused/backgrounded
    window as a bot signal (confirmed: Cloudflare's own error-code docs list
    600xxx as "Generic challenge failure — Bot behavior detected", and losing
    OS focus mid-challenge reproducibly triggers it). Real users can't click
    a widget in a window that isn't focused, so a synthetic click delivered
    to a backgrounded window is itself suspicious.

    BUT: in the default background/off-screen mode (the normal WebUI/queue
    path) this must never actually steal OS focus — bring_to_front() can
    yank foreground focus away from whatever the user is doing (e.g. kicking
    them out of a fullscreen game) just because a queued download hit a
    captcha in the background. Only when the user explicitly opted into a
    visible window (MEDIAFORGE_CAPTCHA_VISIBLE=1 / manual solving) are they
    already looking at and expecting to interact with this window, so
    focus-stealing there is intentional, not a surprise interruption.
    Off-screen mode instead relies on _stealth_launch_args() keeping the
    window at a plausible (not physically-impossible) off-screen position
    so Turnstile's screenX/screenY check doesn't fail regardless of focus.

    Exception: under Docker/Xvfb the display is a virtual framebuffer with no
    human in front of it, so there is nothing to interrupt -- and a foregrounded
    tab is what Turnstile expects from a real user (Page.bringToFront activates
    the tab inside the browser via CDP; it does not require an OS window
    manager). Bringing it to front there removes the unfocused-window bot
    signal without any UX downside, which measurably helps auto-solving on
    headless Linux/Docker."""
    if not (_env_flag("MEDIAFORGE_CAPTCHA_VISIBLE") or _in_docker()):
        return
    try:
        page.bring_to_front()
    except Exception:
        pass


# Turnstile-relevant hosts worth logging network responses for — keeps this
# noise-free instead of dumping every image/CSS/analytics request.
_DEBUG_LOG_HOST_MARKERS = ("cloudflare.com", "challenges.cloudflare.com",
                           "cdn-cgi/challenge-platform", "turnstile")


def _attach_debug_listeners(page, logger) -> None:
    """Mirror the browser's console/network/page errors into our own logger.

    Reproduces what a human would see by opening DevTools — but doing that
    manually is exactly what triggers Cloudflare Turnstile error 600010
    (Turnstile has a debugger; statement that fires when DevTools is open and
    fails the challenge as a side effect, independent of any real bot
    signal). Hooking page.on(...) from Playwright gets the same information
    without a human ever opening DevTools, so a real failure can be told
    apart from that observer-effect artifact. Only active when
    MEDIAFORGE_CAPTCHA_DEBUG_LOG=1 — noisy, opt-in for troubleshooting."""
    if not _env_flag("MEDIAFORGE_CAPTCHA_DEBUG_LOG"):
        return

    def _on_console(msg):
        try:
            if msg.type in ("error", "warning"):
                logger.warning(f"[captcha browser console:{msg.type}] {msg.text}")
        except Exception:
            pass

    def _on_pageerror(err):
        try:
            logger.warning(f"[captcha browser pageerror] {err}")
        except Exception:
            pass

    def _on_response(resp):
        try:
            u = resp.url
            if resp.status >= 400 and any(m in u for m in _DEBUG_LOG_HOST_MARKERS):
                logger.warning(f"[captcha browser response] {resp.status} {u}")
        except Exception:
            pass

    def _on_requestfailed(req):
        try:
            if any(m in req.url for m in _DEBUG_LOG_HOST_MARKERS):
                failure = req.failure
                logger.warning(f"[captcha browser requestfailed] {req.url} -> {failure}")
        except Exception:
            pass

    try:
        page.on("console", _on_console)
        page.on("pageerror", _on_pageerror)
        page.on("response", _on_response)
        page.on("requestfailed", _on_requestfailed)
    except Exception:
        pass


def _captcha_timeout(default_seconds: int) -> int:
    """Captcha solve timeout in seconds; overridable via MEDIAFORGE_CAPTCHA_TIMEOUT
    (falls back to *default_seconds* when unset or invalid)."""
    import os
    raw = os.environ.get("MEDIAFORGE_CAPTCHA_TIMEOUT", "")
    try:
        v = int(raw)
        return v if v > 0 else default_seconds
    except (ValueError, TypeError):
        return default_seconds


# Grace (seconds) used by _captcha_force_submit_delay() when the fallback is on
# but no explicit delay was set. Long enough that a host which CAN solve the
# challenge always gets its token and submits through the normal path first.
_DEFAULT_FORCE_SUBMIT_DELAY = 25

# Grace used in "direct submit" mode (Settings → Captcha, or
# MEDIAFORGE_CAPTCHA_DIRECT_SUBMIT=1): short, so the form is submitted almost
# immediately -- the deliberate bypass the standalone H0melab downloader uses.
# Not zero: the loop starts right after the provider button is clicked, so a few
# seconds let the modal's "Weiter" button render first (a submit that lands
# before it is there just retries on the next iteration anyway).
_DIRECT_SUBMIT_DELAY = 3


def _captcha_force_submit_delay() -> int:
    """Seconds the modal solvers wait before submitting the "Weiter" form even
    though the captcha was never solved (0 disables this fallback).

    The SerienStream / AniWorld player-prepare form is normally submitted only
    once every captcha widget in the modal holds a token (see
    _ChallengeSolver.ready_to_submit). That is right when the challenge can
    actually be solved -- but on a GPU-less host it often cannot: under
    Xvfb/Docker on a NAS, Chromium renders WebGL in software (SwiftShader / Mesa
    llvmpipe), Cloudflare scores that fingerprint as a bot and never issues a
    Turnstile token, so ``ready_to_submit`` stays False, the loop spins until the
    timeout and the download sticks at 0 % with nothing submitted. That is the
    one difference from a real desktop (hardware GPU → token in a few seconds)
    that makes the solver "work on my PC but not in the NAS container".

    Submitting after a grace period recovers those cases: SerienStream's
    player-prepare form returns the provider (VOE, ...) URL on submit even when
    the Turnstile is unsolved -- exactly what the standalone H0melab downloader
    relies on by submitting immediately.

    Default: ON inside Docker only. A real desktop either gets the token or
    genuinely cannot be auto-solved; forcing a submit there could also preempt a
    slow-but-successful solve on a site that truly requires the token, so it
    stays OFF unless explicitly enabled. Set MEDIAFORGE_CAPTCHA_FORCE_SUBMIT_DELAY
    to a positive number to enable it anywhere (or change the Docker grace), to 0
    to disable it, or set MEDIAFORGE_CAPTCHA_NO_FORCE_SUBMIT=1 to turn it off
    everywhere including Docker.

    MEDIAFORGE_CAPTCHA_DIRECT_SUBMIT=1 (the Settings → Captcha toggle) overrides
    all of that with a short, always-on grace (_DIRECT_SUBMIT_DELAY): submit
    almost immediately without trying to solve, the H0melab-style bypass.
    """
    import os
    if _env_flag("MEDIAFORGE_CAPTCHA_NO_FORCE_SUBMIT"):
        return 0
    # "Direct submit" (Settings → Captcha): use our bypass straight away, like
    # the H0melab downloader -- submit almost immediately instead of trying to
    # solve first. Enabled everywhere, not only in Docker; wins over the Docker
    # default but not over the kill-switch above.
    if _env_flag("MEDIAFORGE_CAPTCHA_DIRECT_SUBMIT"):
        return _DIRECT_SUBMIT_DELAY
    raw = os.environ.get("MEDIAFORGE_CAPTCHA_FORCE_SUBMIT_DELAY", "")
    if raw:
        try:
            v = int(raw)
            return v if v >= 0 else _DEFAULT_FORCE_SUBMIT_DELAY
        except (ValueError, TypeError):
            pass
    # Unset: on by default only where auto-solving is known to be unreliable.
    return _DEFAULT_FORCE_SUBMIT_DELAY if _in_docker() else 0


def _force_submit_now(since_ts, ready: bool) -> bool:
    """True when a modal's "Weiter" form should be submitted despite no token.

    Fallback gate shared by solve_sto_modal() and verify_aniworld_player().
    *since_ts* is the ``time.time()`` the modal/gate became active (the solver's
    loop start); the grace is measured from there. Fires only when the fallback
    is enabled (see _captcha_force_submit_delay), the challenge is still unsolved
    (``ready`` is False) and the grace has elapsed. Never fires once the widgets
    are solved -- then the caller takes the normal ``ready`` path instead. The
    callers check the provider URL at the top of every loop iteration before
    reaching this, so a cookie-based redirect that needs no submit is already
    captured and this only ever fires when something is genuinely gating.
    """
    if ready:
        return False
    delay = _captcha_force_submit_delay()
    if delay <= 0:
        return False
    return since_ts is not None and (_time.time() - since_ts) >= delay


def _install_stealth(context, ad_home=None, weiter_event=None) -> None:
    """Install ad + fingerprint defences on a patchright context: continuous
    overlay removal, optional WebGL spoof, and (when *ad_home* is given) the
    network ad-blocker."""
    if not _env_flag("MEDIAFORGE_CAPTCHA_NO_OVERLAY_REMOVAL"):
        try:
            context.add_init_script(_AD_OVERLAY_OBSERVER_JS)
        except Exception:
            pass
    if _webgl_spoof_enabled():
        try:
            context.add_init_script(_WEBGL_SPOOF_JS)
        except Exception:
            pass
    if ad_home and _network_adblock_enabled():
        _install_network_adblock(context, ad_home, weiter_event)


def _sync_session_user_agent(page) -> None:
    """Align GLOBAL_SESSION's User-Agent with the real browser UA.

    cf_clearance is bound to the UA that solved the challenge; if later HTTP
    requests use a different UA the cookie is rejected.  In Docker the browser is
    a Linux Chromium while the session UA defaults to a random Windows string —
    a guaranteed mismatch — so copy the browser UA onto the session.
    """
    if _env_flag("MEDIAFORGE_CAPTCHA_NO_UA_SYNC"):
        return
    try:
        ua = page.evaluate("() => navigator.userAgent")
    except Exception:
        return
    if ua and isinstance(ua, str):
        try:
            from ..config import GLOBAL_SESSION, store_clearance
            GLOBAL_SESSION.headers["User-Agent"] = ua
            # Every other thread too: the clearance cookie is bound to this UA.
            store_clearance(user_agent=ua)
        except Exception:
            pass


def _publish_solve_cookies(context) -> None:
    """Put the solved context's cookies into this thread's session and the
    clearance cookies among them into every thread's (config.store_clearance)."""
    from ..config import GLOBAL_SESSION, store_clearance
    try:
        cookies = context.cookies()
    except Exception:
        return
    for cookie in cookies:
        GLOBAL_SESSION.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain", "").lstrip("."),
        )
    store_clearance(cookies)


class CaptchaEnvironmentError(Exception):
    """This machine cannot run the captcha browser at all.

    Distinct from a solve that simply failed: nothing is wrong with the code or
    with the site, the host is missing something it needs (on Linux: any usable
    X display). Raised BEFORE Chromium is launched, because a headless=False
    launch without a display does not produce a usable error -- it surfaces as
    "TargetClosedError: Target page, context or browser has been closed" with
    the whole Chromium command line attached, which tells the user nothing and
    told telemetry rather too much (see telemetry/sanitize.py's
    strip_browser_launch_noise).

    Handled at each solver's call site as a WARNING plus a detail.captcha event
    with reason "no_display" -- never as a crash report. A missing system
    package is a setup problem, not a defect in MediaForge.
    """


def _require_display() -> None:
    """Raise CaptchaEnvironmentError unless a display is (or could be) available.

    headless=False is not optional here: Cloudflare/Turnstile detects headless
    Chromium and never issues a token, so falling back to headless would trade a
    clear error for a silent, permanent solve failure.
    """
    from ..autodeps import _ensure_xvfb
    if _ensure_xvfb():
        return
    raise CaptchaEnvironmentError(
        "No X display available for the captcha browser. On a headless Linux "
        "host install Xvfb (Debian/Ubuntu: 'apt install xvfb', Arch: "
        "'pacman -S xorg-server-xvfb'), or run the official Docker image, "
        "which ships it. Alternatively set DISPLAY to an existing X server."
    )


class _BrowserHandle:
    """Wraps a patchright context (persistent or ephemeral) + its browser and
    the profile lock, so callers close everything with one call."""

    def __init__(self, context, browser, got_lock):
        self.context = context
        self._browser = browser
        self._got_lock = got_lock
        self._closed = False

    def close(self):
        # Idempotent: the solvers close on their success path AND in their
        # finally clause, and the profile lock must be released exactly once.
        if self._closed:
            return
        self._closed = True
        try:
            self.context.close()
        except Exception:
            pass
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
        if self._got_lock:
            try:
                _PROFILE_LOCK.release()
            except Exception:
                pass


# Set True the first time a launch with the experimental software-GL (llvmpipe)
# flags fails, so subsequent solves in the same process skip straight to the
# known-good renderer instead of repeating a doomed launch attempt.
_experimental_gl_disabled = False


def _launch_browser_context(p, offscreen=False, ad_home=None, weiter_event=None) -> "_BrowserHandle":
    """Launch a hardened patchright context.

    Prefers a persistent profile (stable fingerprint + warm cf_clearance, which
    raises the Turnstile trust score).  Only one solve may use the profile at a
    time; concurrent solves — or any failure to open it — fall back to an
    ephemeral context, so the worst case equals the previous behaviour.
    """
    def _once(experimental_gl):
        args = _stealth_launch_args(offscreen, experimental_gl=experimental_gl)
        ctx_kwargs = _stealth_context_kwargs()
        browser = None
        context = None
        got_lock = False
        if _persistent_profile_enabled() and _PROFILE_LOCK.acquire(blocking=False):
            got_lock = True
            try:
                context = p.chromium.launch_persistent_context(
                    _resolve_profile_dir(), headless=False, args=args, **ctx_kwargs
                )
            except Exception:
                context = None
                try:
                    _PROFILE_LOCK.release()
                except Exception:
                    pass
                got_lock = False
        if context is None:
            browser = p.chromium.launch(headless=False, args=args)
            context = browser.new_context(**ctx_kwargs)
        _install_stealth(context, ad_home=ad_home, weiter_event=weiter_event)
        return _BrowserHandle(context, browser, got_lock)

    # The experimental software-GL (llvmpipe) flags help Turnstile on GPU-less
    # hosts, but on a host without a working software-GL stack they can stop
    # Chromium from launching at all.  So they are best-effort: try them first,
    # and if the launch fails, disable them for the rest of this run and retry
    # with the plain, known-good renderer (SwiftShader).  This guarantees the
    # llvmpipe attempt can never make captcha solving worse than before.
    global _experimental_gl_disabled
    want_gl = (_in_docker() and not _experimental_gl_disabled
               and not _env_flag("MEDIAFORGE_NO_LLVMPIPE"))
    if not want_gl:
        return _once(experimental_gl=False)
    try:
        return _once(experimental_gl=True)
    except Exception as exc:
        _experimental_gl_disabled = True
        try:
            from ..logger import get_logger
            get_logger(__name__).warning(
                "Captcha browser launch failed with experimental software-GL "
                "flags (%s); disabling them for this run and retrying with the "
                "default renderer", _classify_browser_error(exc))
        except Exception:
            pass
        return _once(experimental_gl=False)


def _click_turnstile(page, logger=None) -> bool:
    """Locate the Cloudflare Turnstile iframe and click its checkbox.

    Uses human-like mouse movement (random offsets + step-based move) so that
    Turnstile does not flag the click as automated.

    Removes invisible full-page ad-overlay elements first so that the mouse
    events reach the Turnstile iframe and don't accidentally open an ad tab.

    Returns True if a click was performed.
    """
    if _env_flag("MEDIAFORGE_CAPTCHA_MANUAL"):
        # Manual mode: never synthesise a click.  Report success so the caller
        # stops auto-clicking and simply polls for the token that the user's own
        # click (CLI window / streamed WebUI) will produce.
        if logger:
            logger.debug("Captcha manual mode — auto-click skipped, waiting for user")
        return True
    def _looks_like_turnstile(u):
        u = (u or "").lower()
        return ("challenges.cloudflare.com" in u
                or "cdn-cgi/challenge-platform" in u
                or "turnstile" in u
                or "hcaptcha.com" in u)

    # Locate the Turnstile iframe ELEMENT.  It is frequently nested inside
    # another iframe (the s.to modal / player-iframe), so a top-level
    # page.locator("iframe[...]") can't see it.  Walking page.frames finds the
    # challenge frame at any depth; frame.frame_element() returns the hosting
    # <iframe> whose bounding box is already mapped into top-level page coords.
    iframe_el = None
    try:
        for fr in page.frames:
            if _looks_like_turnstile(fr.url):
                try:
                    el = fr.frame_element()
                except Exception:
                    el = None
                if el:
                    iframe_el = el
                    break
    except Exception:
        pass

    # Fallback: top-frame locator (covers the non-nested case).
    if iframe_el is None:
        for selector in (
            "iframe[src*='challenges.cloudflare.com']",
            "iframe[src*='turnstile']",
            "iframe[src*='cdn-cgi/challenge-platform']",
        ):
            try:
                loc = page.locator(selector).first
                loc.wait_for(state="visible", timeout=1500)
                iframe_el = loc.element_handle()
                if iframe_el:
                    break
            except Exception:
                continue

    if iframe_el is None:
        if logger:
            try:
                urls = [f.url for f in page.frames]
            except Exception:
                urls = []
            logger.warning("No Turnstile iframe found to click; frames=%s" % urls)
        return False

    try:
        try:
            iframe_el.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass

        # Let the widget settle, but accept any usable box.
        box = None
        for _ in range(8):
            b = iframe_el.bounding_box()
            if b and b["width"] > 0 and b["height"] > 0:
                box = b
                if b["width"] > 40:   # fully laid out — good to click
                    break
            page.wait_for_timeout(150)
        if not box:
            if logger:
                logger.warning("Turnstile iframe found but has no bounding box yet")
            return False

        _remove_ad_overlays(page)
        _focus_page(page)

        # Checkbox sits on the left of the widget, vertically centred.
        if box["width"] > 40:
            inset = min(30.0, box["width"] * 0.12)
        else:
            inset = box["width"] / 2
        x = box["x"] + inset + _random.uniform(-2, 2)
        y = box["y"] + box["height"] / 2 + _random.uniform(-2, 2)

        page.mouse.move(x, y, steps=_random.randint(8, 20))
        page.wait_for_timeout(_random.randint(80, 220))
        page.mouse.down()
        page.wait_for_timeout(_random.randint(40, 100))
        page.mouse.up()

        if logger:
            logger.warning(
                "Turnstile checkbox clicked at (%d,%d) [box %dx%d]"
                % (int(x), int(y), int(box["width"]), int(box["height"]))
            )
        return True
    except Exception as e:
        if logger:
            logger.warning("Turnstile click failed: %s" % e)
        return False


def _is_turnstile_token_ready(page) -> bool:
    """Check whether the Turnstile hidden input already carries a token.

    Searches the main document *and* every sub-frame, because s.to renders the
    Turnstile widget inside a modal that may live in a nested frame. Same check
    as _is_challenge_token_ready(page, "turnstile") -- see _TOKEN_READY_JS.
    """
    js = _TOKEN_READY_JS["turnstile"]
    try:
        if page.evaluate(js):
            return True
        for fr in page.frames:
            try:
                if fr.evaluate(js):
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Second-widget support (reCAPTCHA / hCaptcha stacked below Turnstile)
# ---------------------------------------------------------------------------
# Some VOE modals ("Video wird vorbereitet...") stack a second checkbox
# captcha *underneath* the Cloudflare Turnstile widget in the same form.
# Turns out this second "I'm not a robot ☺" box is NOT real Google reCAPTCHA
# (the icon is a plain smiley, not the reCAPTCHA robot glyph, and there is no
# google.com/recaptcha iframe on the page at all) — it's VOE's own fake
# checkbox: a plain <input type="checkbox"> + label with client-side JS that
# blocks submit ("Please tick this box if you want to proceed.") until it's
# ticked. Only Turnstile was being auto-solved, so "Weiter" got clicked while
# this plain checkbox was still unticked. The helpers below detect *all*
# checkbox-style challenge widgets present on the page — both real iframe
# captchas (Turnstile/reCAPTCHA/hCaptcha) and this kind of plain in-page
# checkbox — click whichever ones aren't solved yet, and only report "ready"
# once every widget actually present has a token / is checked.

_HUMAN_CHECKBOX_KEYWORDS = ("robot", "roboter", "human", "mensch", "captcha", "bot")

# Whole words only. A plain substring test matched "bot" inside ordinary German
# words ("Angebot", "verboten"), so any unrelated checkbox near such a word --
# a cookie banner, a settings toggle -- counted as a captcha that never became
# "ready", and the form was never submitted.
_HUMAN_CHECKBOX_PATTERN = r"\b(?:" + "|".join(_HUMAN_CHECKBOX_KEYWORDS) + r")\b"

# The candidate test the two snippets below share. Skipped:
#  * checkboxes inside <altcha-widget>: ALTCHA's own box is driven as the
#    'altcha' kind, which knows when its proof of work is still running.
#    Counted twice, the box got clicked mid-verification by the 'checkbox'
#    handler, which restarts the computation.
#  * checkboxes that are not rendered at all (display:none, a detached
#    template, a honeypot): nobody could tick them, so they would never be
#    "ready" either.
_HUMAN_CHECKBOX_CANDIDATES_JS = """
  const re = new RegExp(pattern, 'i');
  const candidates = [];
  for (const cb of Array.from(document.querySelectorAll('input[type="checkbox"]'))) {
    if (cb.disabled) continue;
    if (cb.closest('altcha-widget')) continue;
    if (!cb.getClientRects().length) continue;
    let text = '';
    if (cb.id) {
      try {
        const lbl = document.querySelector(`label[for="${CSS.escape(cb.id)}"]`);
        if (lbl) text += ' ' + lbl.textContent;
      } catch (e) {}
    }
    const pl = cb.closest('label');
    if (pl) text += ' ' + pl.textContent;
    if (cb.parentElement) text += ' ' + cb.parentElement.textContent;
    if (re.test(text)) candidates.push(cb);
  }
"""

# Scans every checkbox <input> on the page/frame for one whose label/parent
# text mentions "robot"/"human"/etc. Returns 'checked' | 'unchecked' | null.
_HUMAN_CHECKBOX_SCAN_JS = (
    "(pattern) => {"
    + _HUMAN_CHECKBOX_CANDIDATES_JS
    + """
  if (!candidates.length) return null;
  // Ready only when every such box is ticked, not just the first one found.
  return candidates.every(cb => cb.checked) ? 'checked' : 'unchecked';
}
""")

# Same scan, but marks the matching unchecked box with a data attribute so
# Playwright can locate + click it as a real element (native click, not a
# simulated mouse-move — it's a normal form control, not an iframe overlay).
_HUMAN_CHECKBOX_MARK_JS = (
    "(pattern) => {"
    + _HUMAN_CHECKBOX_CANDIDATES_JS
    + """
  for (const cb of candidates) {
    if (cb.checked) continue;
    cb.setAttribute('data-mf-human-cb', '1');
    return true;
  }
  return false;
}
""")


def _human_checkbox_state(page):
    """Return 'checked' / 'unchecked' if a plain "I'm not a robot"-style
    checkbox is found anywhere on the page (main document or any frame),
    else None."""
    for ctx in [page] + list(page.frames):
        try:
            r = ctx.evaluate(_HUMAN_CHECKBOX_SCAN_JS, _HUMAN_CHECKBOX_PATTERN)
        except Exception:
            r = None
        if r:
            return r
    return None


def _click_human_checkbox(page, logger=None) -> bool:
    """Find and click a plain (non-iframe) "I'm not a robot"-style checkbox."""
    if _env_flag("MEDIAFORGE_CAPTCHA_MANUAL"):
        if logger:
            logger.debug("Captcha manual mode — auto-click skipped (checkbox)")
        return True
    for ctx in [page] + list(page.frames):
        try:
            found = ctx.evaluate(_HUMAN_CHECKBOX_MARK_JS, _HUMAN_CHECKBOX_PATTERN)
        except Exception:
            found = False
        if not found:
            continue
        try:
            loc = ctx.locator('[data-mf-human-cb="1"]').first
            loc.wait_for(state="attached", timeout=1000)
            loc.scroll_into_view_if_needed(timeout=1500)
            _focus_page(page)
            loc.click(timeout=2000)
            if logger:
                logger.warning("Clicked plain 'not a robot' checkbox")
            return True
        except Exception as e:
            if logger:
                logger.warning(f"Human-checkbox click failed: {e}")
            return False
    return False


# ---------------------------------------------------------------------------
# ALTCHA support (proof-of-work widget, seen stacked next to Turnstile on
# some s.to modals)
# ---------------------------------------------------------------------------
# ALTCHA (https://altcha.org) is not an iframe challenge and not a plain
# checkbox — it's a <altcha-widget> custom element that runs a client-side
# proof-of-work computation. States: 'unverified' | 'verifying' | 'verified' |
# 'error' | 'expired' | 'code'. Searches every frame, same as the other
# challenge kinds, since a modal can embed the widget in a sub-frame.
#
# Its JS API (el.getState(), el.verify()) is defined by the page's own script
# -- and patchright runs page.evaluate() in an ISOLATED world by default
# (isolated_context=True, to avoid the Runtime.enable leak). An isolated world
# shares the DOM but none of the page's JavaScript objects, so custom-element
# methods do not exist there. The state check used to rely on getState() alone
# and fell back to a "state" attribute the widget never sets: under patchright
# it read 'unverified' forever. The widget still got solved (its checkbox was
# clicked as a plain robot checkbox), but the solver kept waiting for a
# 'verified' it could not see and never submitted the form -- the captchas
# showed as solved while "Weiter" was never clicked.
#
# So everything is read from the DOM, which every world shares: the widget
# mirrors its state into a data-state attribute on its inner container (light
# DOM on s.to; an open shadow root is searched too), and a verified widget
# carries its payload in a hidden form field. Verification is started the way
# a person starts it, by clicking the widget's checkbox. getState()/verify()
# are still used where they are visible (plain Playwright, main world).

_ALTCHA_STATE_JS = """
() => {
  const el = document.querySelector('altcha-widget');
  if (!el) return null;
  try {
    if (typeof el.getState === 'function') return el.getState();
  } catch (e) {}
  const root = el.shadowRoot || el;
  const inner = root.querySelector('[data-state]');
  if (inner && inner.getAttribute('data-state')) return inner.getAttribute('data-state');
  const field = root.querySelector('input[type="hidden"]');
  if (field && field.value) return 'verified';
  return el.getAttribute('state') || 'unverified';
}
"""

# Only works where the page's own objects are visible (see above); the caller
# falls back to clicking the widget's checkbox when this returns false.
_ALTCHA_VERIFY_JS = """
() => {
  const el = document.querySelector('altcha-widget');
  if (!el) return false;
  try {
    if (typeof el.verify === 'function') {
      el.verify();
      return true;
    }
  } catch (e) {}
  return false;
}
"""


def _altcha_widget_state(page):
    """Return the ALTCHA widget's state ('unverified'/'verifying'/'verified'/
    'error'/'expired'/'code'), or None if no <altcha-widget> is present on the
    page or in any frame."""
    for ctx in [page] + list(page.frames):
        try:
            r = ctx.evaluate(_ALTCHA_STATE_JS)
        except Exception:
            r = None
        if r:
            return r
    return None


def _trigger_altcha_widget(page, logger=None) -> bool:
    """Start (or confirm already-running) ALTCHA proof-of-work verification.

    Uses the widget's own verify() where it is visible, and otherwise clicks
    the widget's checkbox, which starts the same computation (see the ALTCHA
    notes above for why verify() is usually not visible under patchright).
    """
    if _env_flag("MEDIAFORGE_CAPTCHA_MANUAL"):
        if logger:
            logger.debug("Captcha manual mode — auto-verify skipped (altcha)")
        return True
    _focus_page(page)
    for ctx in [page] + list(page.frames):
        try:
            state = ctx.evaluate(_ALTCHA_STATE_JS)
        except Exception:
            state = None
        if not state:
            continue  # no widget in this frame
        if state in ("verified", "verifying"):
            # Done, or computing right now -- never restart a running proof of
            # work: a second start aborts the first and begins from zero.
            return True
        try:
            if ctx.evaluate(_ALTCHA_VERIFY_JS):
                if logger:
                    logger.warning("Triggered ALTCHA proof-of-work verification")
                return True
        except Exception:
            pass
        try:
            box = ctx.locator('altcha-widget input[type="checkbox"]').first
            box.scroll_into_view_if_needed(timeout=1500)
            box.click(timeout=2000)
            if logger:
                logger.warning("Clicked the ALTCHA checkbox to start its proof of work")
            return True
        except Exception as e:
            if logger:
                logger.warning(f"ALTCHA checkbox click failed: {e}")
            return False
    if logger:
        logger.debug("No altcha-widget found to verify")
    return False


_CHALLENGE_IFRAME_SELECTORS = {
    "turnstile": (
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[src*='turnstile']",
        "iframe[src*='cdn-cgi/challenge-platform']",
    ),
    "recaptcha": (
        "iframe[src*='google.com/recaptcha']",
        "iframe[src*='recaptcha.net']",
    ),
    "hcaptcha": (
        "iframe[src*='hcaptcha.com']",
    ),
}

def _token_ready_js(selector: str) -> str:
    """JS that answers "does every live widget matching *selector* hold a token?".

    querySelector() used to look at the first match only. With two widgets of
    the same kind on a page (one in a login dialog that is not even open, one
    in the modal that matters) that could be the empty one, and the solver
    then waited for a token that was never coming. Now every match whose widget
    is actually rendered must carry one; a hidden input has no layout box of
    its own, so its widget container (the parent) decides. Only if none is
    rendered at all are all of them considered, as before.
    """
    return (
        "() => {"
        " const els = Array.from(document.querySelectorAll('" + selector + "'));"
        " if (!els.length) return false;"
        " const live = els.filter(el => !el.parentElement"
        " || el.parentElement.getClientRects().length > 0);"
        " return (live.length ? live : els)"
        ".every(el => !!(el.value && el.value.length > 20));"
        " }"
    )


_TOKEN_READY_JS = {
    # The id form also covers a widget rendered with a custom
    # response-field-name: Turnstile always names its input's id after the
    # widget, whatever the field's name is.
    "turnstile": _token_ready_js(
        'input[name="cf-turnstile-response"], '
        'input[id^="cf-chl-widget-"][id$="_response"]'
    ),
    "recaptcha": _token_ready_js(
        '#g-recaptcha-response, textarea[name="g-recaptcha-response"]'
    ),
    "hcaptcha": _token_ready_js('textarea[name="h-captcha-response"]'),
}


def _looks_like_challenge_iframe(u: str, kind: str) -> bool:
    u = (u or "").lower()
    if kind == "turnstile":
        return ("challenges.cloudflare.com" in u
                or "cdn-cgi/challenge-platform" in u
                or "turnstile" in u)
    if kind == "recaptcha":
        return "google.com/recaptcha" in u or "recaptcha.net" in u
    if kind == "hcaptcha":
        return "hcaptcha.com" in u
    return False


def _present_challenge_kinds(page) -> set:
    """Which challenge kinds currently need attention on the page: the iframe
    captchas ('turnstile' / 'recaptcha' / 'hcaptcha') plus 'checkbox' for a
    plain in-page "I'm not a robot" checkbox (VOE's fake-captcha pattern) plus
    'altcha' for a proof-of-work <altcha-widget>. A modal can show more than
    one at once (e.g. Turnstile + a plain checkbox stacked below it, or
    Turnstile + ALTCHA), so this returns a set."""
    kinds = set()
    try:
        for fr in page.frames:
            for kind in ("turnstile", "recaptcha", "hcaptcha"):
                if kind not in kinds and _looks_like_challenge_iframe(fr.url, kind):
                    kinds.add(kind)
    except Exception:
        pass
    if _human_checkbox_state(page) is not None:
        kinds.add("checkbox")
    if _altcha_widget_state(page) is not None:
        kinds.add("altcha")
    return kinds


def _is_challenge_token_ready(page, kind: str) -> bool:
    """Like _is_turnstile_token_ready(), generalised to reCAPTCHA/hCaptcha and
    to the plain 'checkbox' kind (ready == the box is ticked)."""
    if kind == "checkbox":
        return _human_checkbox_state(page) == "checked"
    if kind == "altcha":
        return _altcha_widget_state(page) == "verified"
    js = _TOKEN_READY_JS.get(kind)
    if not js:
        return False
    try:
        if page.evaluate(js):
            return True
        for fr in page.frames:
            try:
                if fr.evaluate(js):
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return False


def _click_challenge_checkbox(page, kind: str, logger=None) -> bool:
    """Locate a checkbox-captcha iframe of *kind* and click it.

    Same human-like-mouse-move approach as _click_turnstile(), generalised so
    it also works for reCAPTCHA's / hCaptcha's checkbox iframe. The plain
    'checkbox' kind (no iframe involved) is delegated to
    _click_human_checkbox().
    """
    if kind == "checkbox":
        return _click_human_checkbox(page, logger)
    if kind == "altcha":
        return _trigger_altcha_widget(page, logger)

    if _env_flag("MEDIAFORGE_CAPTCHA_MANUAL"):
        if logger:
            logger.debug(f"Captcha manual mode — auto-click skipped ({kind})")
        return True

    iframe_el = None
    try:
        for fr in page.frames:
            if _looks_like_challenge_iframe(fr.url, kind):
                try:
                    el = fr.frame_element()
                except Exception:
                    el = None
                if el:
                    iframe_el = el
                    break
    except Exception:
        pass

    if iframe_el is None:
        for selector in _CHALLENGE_IFRAME_SELECTORS.get(kind, ()):
            try:
                loc = page.locator(selector).first
                loc.wait_for(state="visible", timeout=1500)
                iframe_el = loc.element_handle()
                if iframe_el:
                    break
            except Exception:
                continue

    if iframe_el is None:
        if logger:
            logger.debug(f"No {kind} iframe found to click")
        return False

    try:
        try:
            iframe_el.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass

        box = None
        for _ in range(8):
            b = iframe_el.bounding_box()
            if b and b["width"] > 0 and b["height"] > 0:
                box = b
                if b["width"] > 40:
                    break
            page.wait_for_timeout(150)
        if not box:
            if logger:
                logger.warning(f"{kind} iframe found but has no bounding box yet")
            return False

        _remove_ad_overlays(page)
        _focus_page(page)

        if box["width"] > 40:
            inset = min(30.0, box["width"] * 0.12)
        else:
            inset = box["width"] / 2
        x = box["x"] + inset + _random.uniform(-2, 2)
        y = box["y"] + box["height"] / 2 + _random.uniform(-2, 2)

        page.mouse.move(x, y, steps=_random.randint(8, 20))
        page.wait_for_timeout(_random.randint(80, 220))
        page.mouse.down()
        page.wait_for_timeout(_random.randint(40, 100))
        page.mouse.up()

        if logger:
            logger.warning(
                f"{kind} checkbox clicked at (%d,%d) [box %dx%d]"
                % (int(x), int(y), int(box["width"]), int(box["height"]))
            )
        return True
    except Exception as e:
        if logger:
            logger.warning(f"{kind} click failed: {e}")
        return False


class _ChallengeSolver:
    """Drives *all* checkbox-captcha widgets present in a modal (not just
    Turnstile) across a polling loop.

    Clicks each unsolved widget (with an 8s grace period before re-clicking
    one that still has no token — a checkbox mid-validation resets if
    clicked again), and reports "ready" only once every widget currently on
    the page has a token, so the caller doesn't submit the form while a
    second, stacked captcha (e.g. a reCAPTCHA "I'm not a robot" box under
    Turnstile) is still unticked.
    """

    def __init__(self):
        self._clicked = {}
        self._last_click = {}
        self._first_seen = {}

    def ready_to_submit(self, page, logger=None) -> bool:
        kinds = _present_challenge_kinds(page)
        if not kinds:
            return False
        all_ready = True
        now = _time.time()
        for kind in kinds:
            if _is_challenge_token_ready(page, kind):
                continue
            all_ready = False
            if kind not in self._first_seen:
                self._first_seen[kind] = now
            if not self._clicked.get(kind):
                # Give a freshly-rendered widget 3-4s to finish settling
                # before the very first click. Clicking the instant its
                # iframe/element appears in the DOM lands before Cloudflare's
                # own JS has finished wiring up its listeners and risk
                # assessment for that widget — an interaction that arrives
                # "too early" reads as invalid/scripted and fails the
                # challenge outright, independent of how human the click
                # itself looks. Only the first click per kind waits; retries
                # after the 8s grace period below click immediately.
                if now - self._first_seen[kind] < _random.uniform(3.0, 4.0):
                    continue
                if _click_challenge_checkbox(page, kind, logger):
                    self._clicked[kind] = True
                    self._last_click[kind] = now
                    page.wait_for_timeout(_random.randint(1500, 2500))
            elif now - self._last_click.get(kind, 0) > 8:
                self._clicked[kind] = False
        return all_ready


# Where the submit ("Weiter") button is looked for, most specific first: the
# form that holds the captcha widgets (on s.to <form id="player-prepare-form">
# with Turnstile, ALTCHA and "Weiter"). The plain "first visible submit button"
# entries are only tried on the top-level page, for widgets that sit outside
# any form -- never in sub-frames, where they could hit some unrelated form.
# ":has()" and ":visible" are Playwright selector features.
_FORM_SUBMIT_SELECTORS = tuple(
    f'form:has({widget}) button[type="submit"]:visible'
    for widget in (
        "altcha-widget",
        'input[name="cf-turnstile-response"]',
        'input[id^="cf-chl-widget-"]',
        'textarea[name="g-recaptcha-response"]',
        'textarea[name="h-captcha-response"]',
        "input[data-mf-human-cb]",
    )
)
_PAGE_SUBMIT_SELECTORS = (
    'button[type="submit"]:visible',
    'input[type="submit"]:visible',
)

# Fallback when the click itself fails (something covers the button, or it
# never settles): submit its form directly. requestSubmit() runs the same steps
# a click does -- validation, the "submit" event the page listens for, then
# the navigation into the form's target -- it just cannot be intercepted by an
# overlay. A native DOM method, so it also works from an isolated world.
_REQUEST_SUBMIT_JS = """
(btn) => {
  const form = btn.form || btn.closest('form');
  if (!form) return false;
  if (typeof form.requestSubmit === 'function') {
    form.requestSubmit(btn.form === form ? btn : undefined);
  } else {
    btn.click();
  }
  return true;
}
"""


def _submit_challenge_form(page, logger=None) -> bool:
    """Submit the captcha form (click "Weiter"). True if it was submitted.

    This used to be page.locator('button[type="submit"]') + wait_for() +
    click() with Playwright's default 30 s timeout, failures swallowed:
    * locators are strict, so a second submit button anywhere on the page (a
      search or login form) made every attempt throw a strict-mode violation
      and the form was never submitted at all;
    * a button covered by an overlay made every attempt hang for 30 s;
    * the generic solvers said nothing about either.
    Now the button is looked up inside the form that holds the widgets, the
    click has a short timeout, a failed click falls back to requestSubmit(),
    and failures are logged.
    """
    contexts = [(page, _FORM_SUBMIT_SELECTORS + _PAGE_SUBMIT_SELECTORS)]
    try:
        contexts += [(fr, _FORM_SUBMIT_SELECTORS)
                     for fr in page.frames if fr != page.main_frame]
    except Exception:
        pass

    for ctx, selectors in contexts:
        btn = None
        for selector in selectors:
            try:
                matches = ctx.locator(selector)
                if matches.count():
                    btn = matches.first
                    break
            except Exception:
                continue
        if btn is None:
            continue

        try:
            btn.scroll_into_view_if_needed(timeout=1500)
        except Exception:
            pass
        try:
            btn.click(timeout=4000)
            return True
        except Exception as e:
            if logger:
                logger.warning("Submit button click failed (%s) — submitting the form directly",
                               str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        try:
            if btn.evaluate(_REQUEST_SUBMIT_JS):
                return True
        except Exception as e:
            if logger:
                logger.warning("Submitting the captcha form failed: %s",
                               str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        return False

    if logger:
        logger.debug("No submit button found for the captcha form")
    return False


def _is_captcha_page_dom(page) -> bool:
    """Lightweight DOM query to detect an active CF challenge — avoids full page.content() serialization."""
    try:
        return page.evaluate(
            """() => {
              const t = (document.title || '').toLowerCase();
              if (t.includes('just a moment') || t.includes('attention required')) return true;
              return !!document.querySelector(
                '#challenge-running, #cf-challenge-running, .cf-turnstile,'
                + ' [class*="challenge-"], [id*="challenge-"]'
              );
            }"""
        )
    except Exception:
        return True  # assume still on captcha page if evaluation fails


def is_captcha_page(html: str, status_code: int = 200) -> bool:
    """Detect Cloudflare challenge / CAPTCHA pages.

    Used by: mediaforge.extractors.provider.voe, to decide when to fall back
    to solve_captcha().
    """
    if status_code in (403, 503):
        return True

    lower = html.lower()
    indicators = [
        "just a moment",
        "cf-turnstile",
        "checking your browser",
        "enable javascript and cookies",
        "ddos protection by cloudflare",
        "<title>attention required",
        "cdn-cgi/challenge-platform",
        "challenges.cloudflare.com",
        "challenge-running",
        "cf_chl_",
        "jschl-answer",
        "<title>just a moment",
        "hcaptcha.com",
        "newassets.hcaptcha",
        "g-recaptcha",
        # legacy aniworld check kept for safety
        "<title>stream wird vorbereitet...</title>",
        # s.to inline Turnstile modal
        "player-prepare-turnstile",
        # ALTCHA proof-of-work widget, sometimes stacked next to Turnstile
        "altcha-widget",
    ]
    return any(ind in lower for ind in indicators)


def solve_captcha(url: str):
    """
    Solve a CAPTCHA for *url*.

    - WebUI mode  (queue_id set in threading-local): streams screenshots to the
      Web UI so the user can click inside the browser; injects cookies afterwards.
    - CLI mode: opens a visible browser window and waits for the user to solve.

    After a successful solve all browser cookies are injected into GLOBAL_SESSION
    so subsequent requests work without re-solving.

    Returns the final URL (str) on success — for redirect-based captchas this is
    the provider URL captured from an iframe.  Returns None on timeout / error.
    Callers that don't need the URL can ignore the return value.

    Used by: mediaforge.extractors.provider.voe, after is_captcha_page()
    detects a Cloudflare challenge on a VOE response.
    """
    queue_id = getattr(_local, "queue_id", None)
    if queue_id is not None:
        return _solve_captcha_interactive(url, queue_id)
    return _solve_captcha_cli(url)


def _solve_captcha_cli(url: str) -> bool:
    """CLI mode captcha solver — opens a visible browser, injects cookies on success."""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "patchright ist nicht installiert. "
            "Bitte installieren mit: pip install patchright && patchright install chromium"
        )

    from ..logger import get_logger
    from ..telemetry import client as telemetry_client
    from ..telemetry import events as telemetry_events
    logger = get_logger(__name__)

    with _captcha_lock:
        logger.warning(f"CAPTCHA detected for {url} — opening browser for manual solving")

        try:
            _require_display()
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=False)
                context = browser.new_context(ignore_https_errors=True)
                page = context.new_page()
                _attach_debug_listeners(page, logger)
                page.goto(url, wait_until="domcontentloaded")
                _focus_page(page)

                timeout = _captcha_timeout(300)  # default 5 minutes
                start = _time.time()
                solved = False
                # Set by the player-iframe branch below only. It used to be
                # unbound for the other two ways a solve can succeed (clearance
                # cookie, challenge gone), so a successful solve died on the
                # return statement with UnboundLocalError -- caught by the
                # generic handler, logged at ERROR (a crash report) and
                # returned as a failure.
                final_url = None
                challenge_solver = _ChallengeSolver()

                while _time.time() - start < timeout:
                    # Download cancelled while we were solving: stop here and let
                    # the browser go, same as the web-UI and s.to-modal solvers.
                    # Checked first in the loop so tear-down happens within one
                    # iteration of the click on "Cancel". Before this, the CLI
                    # solver ignored a cancel entirely and kept a visible browser
                    # window open for up to five minutes on a job the user had
                    # already stopped -- and the except CaptchaCancelled clause
                    # below could never fire.
                    _raise_if_cancelled()

                    # Standard Cloudflare full-page challenge
                    if any(c["name"] == "cf_clearance" for c in context.cookies()):
                        solved = True
                        break

                    # s.to modal: form target="player-iframe" — after Weiter the VOE URL
                    # loads into that iframe. The modal HTML stays on the page, so
                    # is_captcha_page() would never become False. Instead poll the frame.
                    for frame in page.frames:
                        if frame.name == "player-iframe":
                            fu = frame.url
                            if fu and fu not in ("about:blank", "", url):
                                final_url = fu
                                solved = True
                                break
                    if solved:
                        break

                    # Check for classic full-page solve using lightweight DOM query
                    if not _is_captcha_page_dom(page):
                        solved = True
                        break

                    # Click any unsolved captcha checkbox (Turnstile, plus a
                    # second stacked reCAPTCHA/hCaptcha widget if present) and
                    # only submit once every widget on the page has a token.
                    if challenge_solver.ready_to_submit(page, logger):
                        _focus_page(page)
                        if _submit_challenge_form(page, logger):
                            page.wait_for_timeout(2000)

                    _time.sleep(1.5)

                if solved:
                    if not final_url:
                        # Solved without a player iframe: the page itself is
                        # the result, as in the web-UI solver.
                        try:
                            final_url = page.url
                        except Exception:
                            final_url = url
                    _publish_solve_cookies(context)
                    logger.info("CAPTCHA solved — cookies injected into session")
                else:
                    logger.warning("CAPTCHA timeout after 5 minutes")
                    telemetry_client.submit(telemetry_events.build_feature_detail_event(
                        "detail.captcha", action="solve", status="timeout",
                        metadata={"mode": "cli", "timeout_seconds": timeout},
                    ))

                browser.close()

            return final_url if solved else None

        except CaptchaCancelled:
            # The user cancelled the download while this solve was running.
            # Handled exactly like the web-UI and s.to-modal solvers below: an
            # info-level line, NO telemetry event, and re-raised as the message
            # the queue worker books as "cancelled". Without this clause the
            # generic handler underneath caught it and logged it at ERROR level,
            # which the telemetry log handler turns into a crash report -- a user
            # pressing Cancel filed as an application defect.
            #
            # The visible browser is torn down by the enclosing
            # "with sync_playwright()" block on the way out, so leaving
            # browser.close() unreached here does not leak a Chromium process
            # (same as the generic handler underneath, which never reached it
            # either).
            logger.info("CAPTCHA solve aborted — download cancelled by the user")
            raise RuntimeError("Download cancelled")

        except CaptchaEnvironmentError as e:
            # Host cannot run the browser at all -- actionable for the user,
            # not a defect, so WARNING and no crash report.
            logger.warning("Captcha browser unavailable: %s", e)
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.captcha", action="solve", status="error",
                metadata={"mode": "cli", "error_type": type(e).__name__,
                          "reason": "no_display"},
            ))
            return None
        except Exception as e:
            # Logged without the exception text and without exc_info: a browser
            # launch failure carries the full Chromium command line, including
            # every provider domain from --host-resolver-rules. See the same
            # handler in solve_sto_modal.
            _reason = _classify_browser_error(e)
            logger.error("Error while solving CAPTCHA: %s (%s)", type(e).__name__, _reason)
            logger.debug("CAPTCHA solve failure detail", exc_info=True)
            telemetry_client.submit(telemetry_events.build_feature_detail_event(
                "detail.captcha", action="solve", status="error",
                metadata={"mode": "cli", "error_type": type(e).__name__,
                          "reason": _reason},
            ))
            return None


class CaptchaSession:
    """Holds state for an in-progress interactive captcha solve (web UI mode)."""

    def __init__(self):
        self._screenshot = b""
        self._screenshot_lock = _threading.Lock()
        self._click_queue = _queue_module.Queue()
        self.done = False
        self.result_url = None

    def get_screenshot(self) -> bytes:
        """Return the most recent JPEG screenshot of the solving browser.

        Used by: mediaforge.web.routes.captcha (streams this to the Web UI).
        """
        with self._screenshot_lock:
            return self._screenshot

    def _store_screenshot(self, data: bytes):
        """Store the latest screenshot (called from the solve loop)."""
        with self._screenshot_lock:
            self._screenshot = data

    def enqueue_click(self, x: int, y: int):
        """Queue a user click (page coordinates) to be replayed on the page.

        Used by: mediaforge.web.routes.captcha, forwarding clicks the user
        makes on the streamed screenshot in the Web UI.
        """
        self._click_queue.put_nowait((x, y))


def _solve_captcha_interactive(url: str, queue_id: int) -> bool:
    """WebUI mode: stream screenshots, accept clicks, inject cookies on success."""
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "patchright ist nicht installiert. "
            "Bitte installieren mit: pip install patchright && patchright install chromium"
        )

    from ..logger import get_logger
    from ..telemetry import client as telemetry_client
    from ..telemetry import events as telemetry_events
    logger = get_logger(__name__)

    session = CaptchaSession()
    with _active_sessions_lock:
        _active_sessions[queue_id] = session

    if _on_captcha_start is not None:
        try:
            _on_captcha_start(queue_id, url)
        except Exception:
            pass

    # Closed in the finally below as well: an exception between the launch and
    # the close on the success path (a page.goto timeout, a failed evaluate)
    # used to leave the persistent-profile lock taken until the process ended,
    # so every later solve ran without the warm profile.
    _handle = None
    try:
        # Checked before anything is launched: an extractor's own retry loop
        # (e.g. extractors/provider/voe.py) can call back in here several times
        # after a cancel, and each of those must not cost a browser start.
        _raise_if_cancelled()
        _require_display()
        with sync_playwright() as p:
            # headless=False required for Cloudflare/Turnstile to work.
            # Window pushed off-screen to avoid visible popup on server desktops.
            # Hardened context: persistent profile, realistic locale/timezone/
            # viewport, overlay + WebGL defences.  No network ad-block here — this
            # generic solver must let foreign provider iframes load.
            _handle = _launch_browser_context(p, offscreen=not _env_flag("MEDIAFORGE_CAPTCHA_VISIBLE"))
            context = _handle.context
            page = context.new_page()
            _attach_debug_listeners(page, logger)
            _raise_if_cancelled(_handle)
            page.goto(url)
            _focus_page(page)
            _sync_session_user_agent(page)

            solved = False
            challenge_solver = _ChallengeSolver()
            # A real deadline: each iteration takes a screenshot, polls every
            # frame and then waits 1 s, so counting iterations made the
            # documented 5-minute timeout several minutes longer.
            _solve_deadline = _time.monotonic() + _captcha_timeout(300)
            while _time.monotonic() < _solve_deadline:
                # Download cancelled while we were solving: stop here and let
                # the browser go. Checked first in the loop so the tear-down
                # happens within one iteration (~1s) of the click on "Cancel".
                _raise_if_cancelled(_handle)

                # Stream screenshot to Web UI
                try:
                    shot = page.screenshot(type="jpeg", quality=65)
                    session._store_screenshot(shot)
                except Exception:
                    pass

                # Forward pending click events from Web UI
                while not session._click_queue.empty():
                    try:
                        cx, cy = session._click_queue.get_nowait()
                        page.mouse.click(cx, cy)
                        page.wait_for_timeout(400)
                    except Exception:
                        pass

                # Check for cf_clearance cookie (classic Cloudflare challenge)
                if any(c["name"] == "cf_clearance" for c in context.cookies()):
                    solved = True
                    break

                # s.to modal: poll player-iframe for the VOE URL
                for frame in page.frames:
                    if frame.name == "player-iframe":
                        fu = frame.url
                        if fu and fu not in ("about:blank", "", url):
                            result_url = fu
                            solved = True
                            break
                if solved:
                    break

                # Classic full-page solve (no modal) — lightweight DOM query
                if not _is_captcha_page_dom(page):
                    solved = True
                    break

                # Click any unsolved captcha checkbox (Turnstile, plus a
                # second stacked reCAPTCHA/hCaptcha widget if present) and
                # only submit once every widget on the page has a token.
                if challenge_solver.ready_to_submit(page, logger):
                    _focus_page(page)
                    if _submit_challenge_form(page, logger):
                        page.wait_for_timeout(2000)

                page.wait_for_timeout(1000)

            # Final screenshot
            try:
                shot = page.screenshot(type="jpeg", quality=65)
                session._store_screenshot(shot)
            except Exception:
                pass

            if solved:
                _publish_solve_cookies(context)
                logger.info("CAPTCHA solved — cookies injected into session")
            else:
                logger.warning("CAPTCHA timeout after 5 minutes")
                telemetry_client.submit(telemetry_events.build_feature_detail_event(
                    "detail.captcha", action="solve", status="timeout",
                    metadata={"mode": "webui"},
                ))

            final_url = page.url
            page.wait_for_timeout(400)
            _handle.close()

        # Use the player-iframe URL if captured, otherwise fall back to page URL
        result_url = locals().get("result_url") or _extract_iframe_url(page, url)
        if result_url == url:
            result_url = final_url

        session.result_url = result_url or final_url
        session.done = True

        return result_url if solved else None

    except CaptchaCancelled:
        # The user cancelled the download while this solve was running. Not an
        # error worth a telemetry event — re-raised as the same message the
        # yt-dlp path uses so the queue worker books it as "cancelled".
        logger.info("CAPTCHA solve aborted — download cancelled by the user")
        raise RuntimeError("Download cancelled")

    except CaptchaEnvironmentError as e:
        # This function has no generic except on purpose, so without this branch
        # a missing display would travel up into the extractor's retry loop and
        # be logged there as an ERROR -- a crash report for a missing system
        # package. Same handling as the other two solvers.
        logger.warning("Captcha browser unavailable: %s", e)
        telemetry_client.submit(telemetry_events.build_feature_detail_event(
            "detail.captcha", action="solve", status="error",
            metadata={"mode": "interactive", "error_type": type(e).__name__,
                      "reason": "no_display"},
        ))
        return False

    finally:
        if _handle is not None:
            _handle.close()
        if _on_captcha_end is not None:
            try:
                _on_captcha_end(queue_id)
            except Exception:
                pass
        with _active_sessions_lock:
            _active_sessions.pop(queue_id, None)


def _extract_iframe_url(page, current_url: str) -> str:
    """
    After a modal is dismissed the provider player loads as an iframe on the same
    page (URL never changes).  Scan all frames for the first external URL.
    Returns the iframe URL if found, otherwise *current_url*.
    """
    try:
        from urllib.parse import urlparse
        # removeprefix, not lstrip: see _is_known_provider_url.
        current_netloc = urlparse(current_url).netloc.removeprefix("www.")
        for frame in page.frames:
            u = frame.url
            if not u or u in ("about:blank", current_url):
                continue
            nl = urlparse(u).netloc.removeprefix("www.")
            if nl and nl != current_netloc:
                return u
    except Exception:
        pass
    return current_url


def playwright_get_page_url(url: str) -> str:
    """Solve any CAPTCHA on *url*, then return the final resolved URL for it
    (following redirects) using the shared GLOBAL_SESSION.

    Exported from the package's __init__.py; not currently called elsewhere
    in the app (available for external/API use).
    """
    solve_captcha(url)
    from ..config import GLOBAL_SESSION
    return GLOBAL_SESSION.get(url).url


def _inject_session_cookies(context, url: str) -> None:
    """Copy GLOBAL_SESSION cookies into a patchright browser context."""
    try:
        from ..config import GLOBAL_SESSION
        from urllib.parse import urlparse
        base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
        cookies = [
            {"name": c.name, "value": c.value, "url": base}
            for c in GLOBAL_SESSION.cookies
        ]
        if cookies:
            context.add_cookies(cookies)
    except Exception:
        pass


def _resolvable_sto_host(url: str) -> str:
    """Host of the first s.to mirror (active one first) that this machine's own
    resolver can look up.

    Chromium resolves through the OS, while GLOBAL_SESSION resolves through DoH:
    the host the HTTP request reached can therefore still be unreachable for the
    browser, and page.goto() on it dies with net::ERR_NAME_NOT_RESOLVED instead
    of trying the registered alternative (serienstream.to). Bare-IP mirrors are
    skipped -- their certificate never matches in a browser.

    Raises RuntimeError (with the DNS hint) when no mirror resolves at all.
    """
    import socket
    from urllib.parse import urlparse as _up
    from ..mirrors import _is_ip_host, iter_candidates
    from ..telemetry.classify import DNS_HINT
    for cand_url, _hdrs, _verify, _site, _idx in iter_candidates(url):
        host = _up(cand_url).hostname
        if not host or _is_ip_host(host):
            continue
        try:
            socket.getaddrinfo(host, 443)
            return host
        except socket.gaierror:
            continue
    raise RuntimeError(DNS_HINT)


def solve_sto_modal(episode_url: str, provider_name: str, language_label: str,
                    redirect_url: str = None):
    """
    Navigate to the provider redirect URL (or fall back to the episode page),
    solve any Turnstile modal that appears, and return the player-iframe URL
    (e.g. voe.sx/e/...).  Works in CLI and WebUI mode.

    redirect_url — the provider-specific /r?t=... link; when supplied the
    browser navigates there directly so the Turnstile modal is triggered
    immediately without needing to click a provider button first.

    Returns the provider URL on success, None on timeout.

    Used by: mediaforge.models.s_to.episode.SerienstreamEpisode, to resolve
    the player-iframe URL for an episode's chosen provider.
    """
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "patchright ist nicht installiert. "
            "Bitte installieren mit: pip install patchright && patchright install chromium"
        )

    from ..logger import get_logger
    from ..telemetry import client as telemetry_client
    from ..telemetry import events as telemetry_events
    logger = get_logger(__name__)

    queue_id = getattr(_local, "queue_id", None)
    session_obj = None
    if queue_id is not None:
        session_obj = CaptchaSession()
        with _active_sessions_lock:
            _active_sessions[queue_id] = session_obj
        if _on_captcha_start is not None:
            try:
                _on_captcha_start(queue_id, episode_url)
            except Exception:
                pass

    _handle = None   # closed in the finally below too (see _solve_captcha_interactive)
    try:
        # Checked before anything is launched — see the same call in
        # _solve_captcha_interactive for why.
        _raise_if_cancelled()
        _require_display()

        # Open the episode on a mirror the browser can actually resolve, not
        # blindly on the canonical host (see _resolvable_sto_host).
        from ..mirrors import map_url as _map_url
        _host = _resolvable_sto_host(episode_url)
        episode_url = _map_url(episode_url, _host)
        if redirect_url:
            redirect_url = _map_url(redirect_url, _host)

        # The Turnstile captcha modal lives on the s.to *episode page* itself.
        # It is shown by the in-page player JS when the provider's play button
        # (the element carrying the matching data-play-url) is clicked.
        # Navigating to the /r?t=... redirect URL directly bounces to the s.to
        # homepage, because the token is consumed by the in-page player JS and
        # not by a top-level GET — so we open the episode page and click.
        start_url = episode_url

        with sync_playwright() as p:
            from urllib.parse import urlparse as _urlparse
            # Episode-page netloc — the "home" domain.  Any other netloc is
            # either an ad (blocked) or the provider result (allowed post-submit).
            sto_netloc = _urlparse(episode_url).netloc

            # Created before the context so the ad-blocker can read it:
            # navigations after submit are the provider result, not ads.
            _weiter_submitted = _threading.Event()   # set when submit is clicked

            # Hardened, ad-blocked context: persistent profile, realistic
            # locale/timezone/viewport, overlay + WebGL fingerprint defences.
            _handle = _launch_browser_context(
                p, offscreen=(queue_id is not None) and not _env_flag("MEDIAFORGE_CAPTCHA_VISIBLE"),
                ad_home=sto_netloc, weiter_event=_weiter_submitted,
            )
            context = _handle.context

            _inject_session_cookies(context, episode_url)
            page = context.new_page()
            _attach_debug_listeners(page, logger)
            _raise_if_cancelled(_handle)

            # New-tab guard: s.to has invisible full-page <a target="_blank">
            # ad overlays that open an ad tab on any click.
            #
            # Strategy: use *timing* rather than a domain whitelist.
            # - A tab that opens BEFORE the Weiter/submit button is clicked is
            #   an ad (overlay click during Turnstile mouse movement) → close it.
            # - A tab that opens AFTER Weiter is clicked is the provider result
            #   (s.to opened it as the player) → keep it, regardless of domain.
            #   This correctly handles VOE alias domains like jeanprofessorcentral.com
            #   that we can't predict in advance.
            # - As a fallback, tabs on known provider domains are always kept even
            #   if they somehow open before Weiter.
            _ad_tab_lock = _threading.Lock()
            _provider_tab_urls: list = []

            def _on_new_page(new_pg):
                try:
                    new_pg.wait_for_load_state("commit", timeout=4000)
                    pu = new_pg.url
                    if not pu or pu in ("about:blank", ""):
                        return
                    if _is_sto_url(pu):
                        return  # still on s.to — not a provider result
                    # Keep if: Weiter was already submitted, OR it's a known provider
                    if _weiter_submitted.is_set() or _is_known_provider_url(pu):
                        with _ad_tab_lock:
                            _provider_tab_urls.append(pu)
                    else:
                        # Ad tab from overlay click — close immediately, unless
                        # the ad-tab guard has been disabled.
                        if not _env_flag("MEDIAFORGE_CAPTCHA_NO_ADTAB_GUARD"):
                            try:
                                new_pg.close()
                            except Exception:
                                pass
                except Exception:
                    try:
                        new_pg.close()
                    except Exception:
                        pass

            context.on("page", _on_new_page)

            logger.debug(f"Opening episode page for modal solving: {start_url}")
            page.goto(start_url, wait_until="domcontentloaded")
            _focus_page(page)
            _sync_session_user_agent(page)

            # The captcha modal is triggered by clicking the provider's play
            # button on the episode page.  Derive the data-play-url value from
            # the redirect URL (it is exactly the path+query of /r?t=...) and
            # click the matching element via JS so invisible ad overlays can't
            # intercept the click.
            _remove_ad_overlays(page)

            play_path = None
            if redirect_url:
                _sp = _urlparse(redirect_url)
                play_path = _sp.path + (("?" + _sp.query) if _sp.query else "")

            clicked = False
            if play_path:
                try:
                    clicked = page.evaluate(
                        """(playPath) => {
                            const els = document.querySelectorAll('[data-play-url]');
                            for (const el of els) {
                                if (el.getAttribute('data-play-url') === playPath) {
                                    el.scrollIntoView({block: 'center'});
                                    el.click();
                                    return true;
                                }
                            }
                            return false;
                        }""",
                        play_path,
                    )
                except Exception as _e:
                    logger.debug(f"Provider-button click failed: {_e}")

            if clicked:
                logger.debug(
                    f"Clicked provider button ({play_path}) — waiting for Turnstile modal"
                )
                page.wait_for_timeout(1500)
                _remove_ad_overlays(page)
            else:
                # Fallback (legacy behaviour): the matching play button was not
                # found on the episode page — navigate to the redirect URL
                # directly and hope the modal appears there.
                logger.warning(
                    "Provider play button not found on episode page — "
                    "falling back to direct redirect navigation"
                )
                if redirect_url:
                    page.goto(redirect_url, wait_until="domcontentloaded")

            final_url = None
            weiter_clicked = False
            challenge_solver = _ChallengeSolver()
            start = _time.time()

            while _time.time() - start < _captcha_timeout(90):
                # Download cancelled while we were solving: stop here and let
                # the browser go. Checked first in the loop so the tear-down
                # happens within one iteration (~1s) of the click on "Cancel".
                _raise_if_cancelled(_handle)

                # WebUI: stream screenshots + forward user clicks
                if session_obj is not None:
                    try:
                        session_obj._store_screenshot(page.screenshot(type="jpeg", quality=65))
                    except Exception:
                        pass
                    while not session_obj._click_queue.empty():
                        try:
                            cx, cy = session_obj._click_queue.get_nowait()
                            page.mouse.click(cx, cy)
                            page.wait_for_timeout(300)
                        except Exception:
                            pass

                # ── Provider-URL detection (runs every iteration) ────────────
                # This must run before the Turnstile logic so that a successful
                # cookie-based redirect (no Turnstile at all) is captured
                # immediately without waiting for the 90 s timeout.

                # 1. player-iframe by name (classic s.to behaviour).
                #    IMPORTANT: the form POST to /r first loads an intermediate
                #    s.to redirect page into the iframe before the final provider
                #    URL arrives.  We must skip any URL still on any s.to mirror so we
                #    don't hand a serienstream.to URL to the VOE extractor.
                for frame in page.frames:
                    if frame.name == "player-iframe":
                        fu = frame.url
                        if fu and fu not in ("about:blank", ""):
                            if (not _is_sto_url(fu)
                                    and not _is_captcha_infra_url(fu)):
                                final_url = fu
                                break
                if final_url:
                    logger.debug(f"player-iframe URL found: {final_url}")
                    break

                # 2. Any iframe whose netloc differs from s.to — only trusted
                #    AFTER the Turnstile modal was submitted.  Before that, the
                #    s.to episode page is full of third-party ad iframes whose
                #    netloc differs from s.to; without this gate the solver would
                #    grab an ad iframe, set final_url and close the browser
                #    immediately (captcha never solved).  Known provider domains
                #    are always accepted as a safety net.
                if not final_url:
                    for frame in page.frames:
                        fu = frame.url
                        if not fu or fu in ("about:blank", "", start_url, episode_url):
                            continue
                        if _is_sto_url(fu):
                            continue
                        if _is_captcha_infra_url(fu):
                            continue  # Turnstile widget, not the provider
                        if weiter_clicked or _is_known_provider_url(fu):
                            final_url = fu
                            logger.warning(f"Foreign iframe URL found: {final_url}")
                            break
                if final_url:
                    break

                # 3. Main page navigated to a different domain (direct redirect).
                #    Only trusted after submit / for known providers, so an ad
                #    that hijacks the top frame can't end the solve early.
                if not final_url:
                    try:
                        pu = page.url
                        if (pu and not _is_sto_url(pu)
                                and not _is_captcha_infra_url(pu)):
                            if weiter_clicked or _is_known_provider_url(pu):
                                final_url = pu
                                logger.warning(f"Page navigated to provider: {final_url}")
                    except Exception:
                        pass
                if final_url:
                    break

                # 4. New tab opened by s.to — only accept known provider domains.
                #    Non-provider tabs (ads) are closed by the context handler
                #    above; here we just check if any provider tab was captured.
                with _ad_tab_lock:
                    for _u in reversed(_provider_tab_urls):
                        if not _is_captcha_infra_url(_u):
                            final_url = _u
                            break
                if final_url:
                    logger.debug(f"Provider tab URL found: {final_url}")
                    break

                # ── Captcha solving ──────────────────────────────────────────
                # Clicks every checkbox-style widget present in the modal —
                # not just Turnstile.  VOE's "Video wird vorbereitet..." modal
                # sometimes stacks a second widget (Google reCAPTCHA v2's
                # "I'm not a robot" checkbox) directly underneath Turnstile;
                # submitting while it's still unticked gets the form rejected
                # ("Please tick this box if you want to proceed."), so Weiter
                # is only clicked once *every* widget on the page has a token.
                if not weiter_clicked:
                    ready = challenge_solver.ready_to_submit(page, logger)
                    # Fallback: when the challenge never produces a token (a
                    # GPU-less Docker/NAS whose software-rendered fingerprint
                    # Cloudflare refuses), submit anyway after the grace period
                    # instead of spinning until the timeout. See
                    # _captcha_force_submit_delay() for the full rationale.
                    force = _force_submit_now(start, ready)
                    if ready or force:
                        # Remove ad overlays before clicking Weiter so the
                        # submit button click isn't hijacked by the overlay.
                        _remove_ad_overlays(page)
                        _focus_page(page)
                        # Signal BEFORE the click so the new-tab handler
                        # never races ahead of the flag being set ...
                        _weiter_submitted.set()
                        if _submit_challenge_form(page, logger):
                            logger.warning(
                                "Submit clicked (%s)",
                                "all captcha tokens ready" if ready
                                else "forced after grace without a captcha token")
                            weiter_clicked = True
                        else:
                            # ... and take it back when nothing was submitted.
                            # Left set, the ad-blocker let third-party pages
                            # through and the new-tab handler kept the next ad
                            # tab as "the provider" -- the solve could end on
                            # an ad URL.
                            _weiter_submitted.clear()

                _time.sleep(0.8)

            if final_url:
                _publish_solve_cookies(context)
            else:
                logger.warning("CAPTCHA timeout in solve_sto_modal")
                telemetry_client.submit(telemetry_events.build_feature_detail_event(
                    "detail.captcha", action="solve", status="timeout",
                    metadata={"mode": "sto_modal"},
                ))

            if session_obj is not None:
                try:
                    session_obj._store_screenshot(page.screenshot(type="jpeg", quality=65))
                except Exception:
                    pass

            _handle.close()

        if session_obj is not None:
            session_obj.result_url = final_url
            session_obj.done = True

        return final_url

    except CaptchaCancelled:
        # Deliberately NOT swallowed like the generic error below: returning
        # None here would let SerienstreamEpisode.provider_url fall back to the
        # unresolved s.to URL and start a download the user just cancelled.
        logger.info("CAPTCHA solve aborted — download cancelled by the user")
        raise RuntimeError("Download cancelled")

    except CaptchaEnvironmentError as e:
        from ..logger import get_logger
        get_logger(__name__).warning("Captcha browser unavailable: %s", e)
        telemetry_client.submit(telemetry_events.build_feature_detail_event(
            "detail.captcha", action="solve", status="error",
            metadata={"mode": "sto_modal", "error_type": type(e).__name__,
                      "reason": "no_display"},
        ))
        return None

    except Exception as e:
        from ..logger import get_logger
        _log = get_logger(__name__)
        # No mirror resolves (or the browser still could not resolve one): the
        # user's DNS, not a defect. Tell them in the queue error, keep it out of
        # telemetry (WARNING + a fixed text; the raw Chromium message is not used).
        from ..telemetry.classify import DNS_HINT, is_dns_failure
        if str(e) == DNS_HINT or is_dns_failure(str(e)):
            _log.warning("solve_sto_modal: %s", DNS_HINT)
            raise RuntimeError(DNS_HINT) from None
        _reason = _classify_browser_error(e)
        # Logged WITHOUT the exception text and without exc_info. A failed
        # browser launch raises with the whole Chromium command line attached,
        # which lists every provider domain via --host-resolver-rules (hanime.tv
        # included) plus absolute paths -- exactly what _classify_browser_error()
        # says must never leave this machine. At ERROR level with exc_info the
        # telemetry log handler would have copied all of it into a crash report;
        # even the bare f"{e}" put it in the console and in the log file.
        # telemetry/sanitize.py strips the blob as a second line of defence, but
        # the cheapest place not to leak it is not to format it in the first place.
        _log.error("solve_sto_modal failed: %s (%s)", type(e).__name__, _reason)
        # The full text stays available for local troubleshooting at DEBUG, which
        # telemetry never reads (the handler only looks at ERROR and above).
        _log.debug("solve_sto_modal failure detail", exc_info=True)
        telemetry_client.submit(telemetry_events.build_feature_detail_event(
            "detail.captcha", action="solve", status="error",
            metadata={"mode": "sto_modal", "error_type": type(e).__name__,
                      "reason": _reason},
        ))
        return None

    finally:
        if _handle is not None:
            _handle.close()
        if queue_id is not None:
            if _on_captcha_end is not None:
                try:
                    _on_captcha_end(queue_id)
                except Exception:
                    pass
            with _active_sessions_lock:
                _active_sessions.pop(queue_id, None)


# ---------------------------------------------------------------------------
# AniWorld player gate
# ---------------------------------------------------------------------------

# Starts one host of the episode page in its player. The player-iframe is
# emptied first: it comes up on the page's default host, which must not be
# taken for the requested one. Its lazy loading is switched off so the frame
# loads although it may sit outside the viewport. The click itself goes
# through the page's own handler (it swaps the host's /r?t=... link into the
# iframe), dispatched from JS so no ad overlay can catch it.
_ANIWORLD_START_HOST_JS = """
([provider, languageId]) => {
  const want = provider.trim().toLowerCase();
  const frame = document.getElementById('player-iframe');
  for (const el of document.querySelectorAll('.hb-host-item[data-play-url]')) {
    if ((el.dataset.providerName || '').trim().toLowerCase() !== want) continue;
    if ((el.dataset.languageId || '') !== languageId) continue;
    if (frame) {
      frame.removeAttribute('loading');
      frame.src = 'about:blank';
    }
    el.click();
    if (frame) frame.scrollIntoView({block: 'center'});
    return true;
  }
  return false;
}
"""


def _aniworld_player_url(page, submitted: bool, is_hoster) -> str:
    """The hoster URL the AniWorld player has reached, or None.

    Taken from the player-iframe itself or a frame nested in it; a known
    hoster is taken from any frame. Other third-party frames on the page are
    ads. Once the gate form was submitted, the top-level page leaving AniWorld
    counts too, in case the form did not target the iframe.
    """
    for frame in page.frames:
        try:
            frame_url = frame.url
            parent = frame.parent_frame
        except Exception:
            continue
        if not is_hoster(frame_url):
            continue
        if (frame.name == "player-iframe"
                or (parent is not None and parent.name == "player-iframe")
                or _is_known_provider_url(frame_url)):
            return frame_url
    if submitted:
        try:
            page_url = page.url
        except Exception:
            return None
        if is_hoster(page_url):
            return page_url
    return None


def verify_aniworld_player(url: str, provider: str, language_id):
    """
    Pass AniWorld's player verification for one host and return the hoster
    URL the player loads afterwards (e.g. voe.sx/e/...). None on timeout,
    when the episode page has no such host, or when no captcha browser can
    run.

    AniWorld uses the same player gate as s.to: a host button loads its
    /r?t=... link into the episode page's player-iframe. When the visitor has
    to verify first, that frame answers with a "frameBridge" message instead
    of the hoster, and the episode page opens a modal with Turnstile (plus
    ALTCHA on the stricter tier). Submitting its form loads the hoster into
    the player-iframe. So the episode page is opened, the host is started,
    the widgets are solved and the player-iframe is watched until it leaves
    AniWorld.

    url          -- the episode page (AniworldEpisode._current_url)
    provider     -- the host label as the page shows it (data-provider-name)
    language_id  -- AniWorld's language id (data-language-id), e.g. "1"

    Works in CLI and WebUI mode like solve_sto_modal(): inside a queued
    download (_local.queue_id set) the browser runs offscreen and the Web UI
    gets its screenshots and forwards clicks.

    Used by: mediaforge.models.aniworld_to.episode.AniworldEpisode.provider_url
    """
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError(
            "patchright ist nicht installiert. "
            "Bitte installieren mit: pip install patchright && patchright install chromium"
        )

    from urllib.parse import urlparse as _urlparse

    from ..logger import get_logger
    from ..mirrors import site_for_url
    logger = get_logger(__name__)

    def _is_hoster(candidate: str) -> bool:
        # Host-less URLs (about:blank, data:) and every AniWorld mirror are
        # still the player's own pages, captcha frames are the gate's widgets.
        return (bool(candidate) and bool(_urlparse(candidate).netloc)
                and site_for_url(candidate) != "aniworld"
                and not _is_captcha_infra_url(candidate))

    queue_id = getattr(_local, "queue_id", None)
    session_obj = None
    if queue_id is not None:
        session_obj = CaptchaSession()
        with _active_sessions_lock:
            _active_sessions[queue_id] = session_obj
        if _on_captcha_start is not None:
            try:
                _on_captcha_start(queue_id, url)
            except Exception:
                pass

    _handle = None
    final_url = None
    try:
        # Checked before anything is launched, as in solve_sto_modal().
        _raise_if_cancelled()
        _require_display()

        with sync_playwright() as p:
            # Set right before the gate form is submitted: from then on the
            # ad-blocker lets third-party documents through, so the hoster can
            # load even under an alias domain nobody can list in advance.
            submitted = _threading.Event()
            _handle = _launch_browser_context(
                p, offscreen=(queue_id is not None) and not _env_flag("MEDIAFORGE_CAPTCHA_VISIBLE"),
                ad_home=_urlparse(url).netloc, weiter_event=submitted,
            )
            context = _handle.context

            # The hoster opens in the player-iframe, not in a tab. A new tab
            # is an ad overlay's unless it is a known hoster.
            tab_lock = _threading.Lock()
            hoster_tabs: list = []

            def _on_new_page(new_page):
                try:
                    new_page.wait_for_load_state("commit", timeout=4000)
                    tab_url = new_page.url
                    if _is_hoster(tab_url) and _is_known_provider_url(tab_url):
                        with tab_lock:
                            hoster_tabs.append(tab_url)
                        return
                    if _is_hoster(tab_url) and not _env_flag("MEDIAFORGE_CAPTCHA_NO_ADTAB_GUARD"):
                        new_page.close()
                except Exception:
                    try:
                        new_page.close()
                    except Exception:
                        pass

            context.on("page", _on_new_page)

            _inject_session_cookies(context, url)
            page = context.new_page()
            _attach_debug_listeners(page, logger)
            _raise_if_cancelled(_handle)

            logger.debug("Opening AniWorld episode for the player gate: %s", url)
            page.goto(url, wait_until="domcontentloaded")
            _focus_page(page)
            _sync_session_user_agent(page)
            _remove_ad_overlays(page)

            try:
                started = bool(page.evaluate(
                    _ANIWORLD_START_HOST_JS, [provider or "", str(language_id or "")]))
            except Exception as exc:
                logger.debug("AniWorld host button could not be started: %s",
                             type(exc).__name__)
                started = False
            if not started:
                logger.warning("AniWorld: no %s host for language %s on %s",
                               provider, language_id, url)
                return None
            page.wait_for_timeout(1500)
            _remove_ad_overlays(page)

            solver = _ChallengeSolver()
            start = _time.time()
            while _time.time() - start < _captcha_timeout(90):
                # Cancelled while solving: tear the browser down within one
                # iteration of the click on "Cancel".
                _raise_if_cancelled(_handle)

                # WebUI: stream screenshots, replay the user's clicks.
                if session_obj is not None:
                    try:
                        session_obj._store_screenshot(page.screenshot(type="jpeg", quality=65))
                    except Exception:
                        pass
                    while not session_obj._click_queue.empty():
                        try:
                            x, y = session_obj._click_queue.get_nowait()
                            page.mouse.click(x, y)
                            page.wait_for_timeout(300)
                        except Exception:
                            pass

                # Checked before any solving: without a gate the player goes
                # straight to the hoster.
                final_url = _aniworld_player_url(page, submitted.is_set(), _is_hoster)
                if not final_url:
                    with tab_lock:
                        final_url = hoster_tabs[-1] if hoster_tabs else None
                if final_url:
                    break

                # Submit once every widget in the modal has its token -- or, as a
                # fallback, after the grace period when the challenge never
                # produces one (GPU-less Docker/NAS; see
                # _captcha_force_submit_delay). ready_to_submit() is still called
                # every iteration so the widgets keep getting clicked meanwhile.
                if not submitted.is_set():
                    ready = solver.ready_to_submit(page, logger)
                    force = _force_submit_now(start, ready)
                    if ready or force:
                        _remove_ad_overlays(page)
                        _focus_page(page)
                        submitted.set()
                        if _submit_challenge_form(page, logger):
                            logger.info(
                                "AniWorld player gate submitted (%s)",
                                "all captcha tokens ready" if ready
                                else "forced after grace without a captcha token")
                        else:
                            # Nothing went out: keep blocking third-party pages.
                            submitted.clear()

                _time.sleep(0.8)

            if final_url:
                _publish_solve_cookies(context)
            else:
                logger.warning("AniWorld player gate timed out for %s (language %s)",
                               provider, language_id)

            if session_obj is not None:
                try:
                    session_obj._store_screenshot(page.screenshot(type="jpeg", quality=65))
                except Exception:
                    pass

            _handle.close()

        return final_url

    except CaptchaCancelled:
        # Not swallowed: returning None would report "verification required"
        # for a download the user has just cancelled.
        logger.info("AniWorld player gate aborted -- download cancelled by the user")
        raise RuntimeError("Download cancelled")

    except CaptchaEnvironmentError as exc:
        logger.warning("Captcha browser unavailable: %s", exc)
        return None

    except Exception as exc:
        if cancel_requested():
            # The cancel tore the browser down mid-call; that is no failure.
            logger.info("AniWorld player gate aborted -- download cancelled by the user")
            raise RuntimeError("Download cancelled") from None
        from ..telemetry.classify import DNS_HINT, is_dns_failure
        if str(exc) == DNS_HINT or is_dns_failure(str(exc)):
            logger.warning("verify_aniworld_player: %s", DNS_HINT)
            raise RuntimeError(DNS_HINT) from None
        # Without the exception text: a failed browser launch carries the
        # whole Chromium command line (see solve_sto_modal()).
        logger.warning("verify_aniworld_player failed: %s (%s)",
                       type(exc).__name__, _classify_browser_error(exc))
        logger.debug("verify_aniworld_player failure detail", exc_info=True)
        return None

    finally:
        if _handle is not None:
            _handle.close()
        if session_obj is not None:
            session_obj.result_url = final_url
            session_obj.done = True
        if queue_id is not None:
            if _on_captcha_end is not None:
                try:
                    _on_captcha_end(queue_id)
                except Exception:
                    pass
            with _active_sessions_lock:
                _active_sessions.pop(queue_id, None)
