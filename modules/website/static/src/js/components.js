/**
 * Website Module - Core Components
 * Fullfinity Website Builder
 *
 * Preact-based components for interactive sections:
 * - WebsiteCarousel: Image/content carousel with autoplay
 * - WebsiteParallax: Parallax scrolling background effect
 * - ThemeToggle: Light/dark mode switching
 * - ThemeInit: Theme initialization on page load
 * - LanguageSelector: Website language switching
 */

import {
  registry,
  bottomChrome,
  useState,
  useEffect,
  useRef,
  useCallback,
  html,
  toast,
  api,
  t
} from '/core/static/src/js/framework.js';

// =========================================================================
// WebsiteCarousel Component
// A fully-featured carousel with autoplay, navigation arrows, and indicators
// =========================================================================
registry.component("WebsiteCarousel", function WebsiteCarousel({ id, autoplay = true, interval = 5000 }) {
  const currentSlideRef = useRef(0);
  const autoplayRef = useRef(null);
  const totalSlidesRef = useRef(0);

  useEffect(() => {
    const container = document.getElementById(id);
    if (!container) return;

    const track = container.querySelector(".carousel-track");
    const slides = container.querySelectorAll(".carousel-slide");
    totalSlidesRef.current = slides.length;

    if (slides.length <= 1) return;

    // Navigation function
    function goToSlide(index) {
      const total = totalSlidesRef.current;
      // Handle wrapping
      if (index < 0) index = total - 1;
      if (index >= total) index = 0;

      currentSlideRef.current = index;
      track.style.transform = `translateX(-${index * 100}%)`;

      // Update indicators
      const indicators = container.querySelectorAll(".carousel-indicator");
      indicators.forEach((indicator, i) => {
        if (i === index) {
          indicator.classList.add("active");
          indicator.style.background = "white";
        } else {
          indicator.classList.remove("active");
          indicator.style.background = "transparent";
        }
      });
    }

    // Arrow navigation
    const prevBtn = container.querySelector(".carousel-prev");
    const nextBtn = container.querySelector(".carousel-next");

    function handlePrev() {
      goToSlide(currentSlideRef.current - 1);
      resetAutoplay();
    }

    function handleNext() {
      goToSlide(currentSlideRef.current + 1);
      resetAutoplay();
    }

    if (prevBtn) prevBtn.addEventListener("click", handlePrev);
    if (nextBtn) nextBtn.addEventListener("click", handleNext);

    // Indicator navigation
    const indicators = container.querySelectorAll(".carousel-indicator");
    indicators.forEach((indicator, index) => {
      indicator.addEventListener("click", () => {
        goToSlide(index);
        resetAutoplay();
      });
    });

    // Autoplay
    function startAutoplay() {
      if (autoplay && totalSlidesRef.current > 1) {
        autoplayRef.current = setInterval(() => {
          goToSlide(currentSlideRef.current + 1);
        }, interval);
      }
    }

    function stopAutoplay() {
      if (autoplayRef.current) {
        clearInterval(autoplayRef.current);
        autoplayRef.current = null;
      }
    }

    function resetAutoplay() {
      stopAutoplay();
      startAutoplay();
    }

    // Start autoplay
    if (autoplay) {
      startAutoplay();
    }

    // Pause on hover
    function onMouseEnter() {
      stopAutoplay();
    }

    function onMouseLeave() {
      if (autoplay) startAutoplay();
    }

    container.addEventListener("mouseenter", onMouseEnter);
    container.addEventListener("mouseleave", onMouseLeave);

    // Touch/swipe support
    let touchStartX = 0;

    function onTouchStart(e) {
      touchStartX = e.changedTouches[0].screenX;
      stopAutoplay();
    }

    function onTouchEnd(e) {
      const touchEndX = e.changedTouches[0].screenX;
      const diff = touchStartX - touchEndX;
      const threshold = 50;

      if (diff > threshold) {
        // Swipe left - next
        goToSlide(currentSlideRef.current + 1);
      } else if (diff < -threshold) {
        // Swipe right - prev
        goToSlide(currentSlideRef.current - 1);
      }

      if (autoplay) startAutoplay();
    }

    container.addEventListener("touchstart", onTouchStart, { passive: true });
    container.addEventListener("touchend", onTouchEnd, { passive: true });

    // Keyboard navigation when focused
    function handleKeydown(e) {
      if (e.key === "ArrowLeft") {
        goToSlide(currentSlideRef.current - 1);
        resetAutoplay();
      } else if (e.key === "ArrowRight") {
        goToSlide(currentSlideRef.current + 1);
        resetAutoplay();
      }
    }

    container.setAttribute("tabindex", "0");
    container.addEventListener("keydown", handleKeydown);

    // Cleanup
    return () => {
      stopAutoplay();
      if (prevBtn) prevBtn.removeEventListener("click", handlePrev);
      if (nextBtn) nextBtn.removeEventListener("click", handleNext);
      container.removeEventListener("mouseenter", onMouseEnter);
      container.removeEventListener("mouseleave", onMouseLeave);
      container.removeEventListener("touchstart", onTouchStart);
      container.removeEventListener("touchend", onTouchEnd);
      container.removeEventListener("keydown", handleKeydown);
    };
  }, [id, autoplay, interval]);

  return null;
});

// =========================================================================
// Pop-ups a section opens with Bootstrap's modal: the gallery's lightbox and the video pop-up.
//
// Bootstrap opens the dialog; nothing else fills it. The lightbox is one empty <img> per
// gallery, so the picture clicked is copied in from the tile's `data-image`/`data-caption`.
// The video pop-up's player is written with `data-src` so a closed dialog fetches nothing; it
// gets its real `src` on open, and loses it on close, which is what stops the sound (a hidden
// iframe keeps playing). Both used to open as an empty black box in every theme.
//
// Keyed on markup, not on a theme: any pack's gallery/video section that keeps these class
// names and attributes gets the behaviour.
// =========================================================================
// =========================================================================
// A "Go Back" link on a page a visitor may land on directly — the 404.
//
// The markup ships it hidden and marked `data-back-link`. It is revealed only when the visitor
// came from another page of this same site: that is the one case where going back keeps them on
// the site. Someone who arrived from a search result, a bookmark or another site was otherwise
// offered a button that left the site or did nothing. Keyed on markup, not on a theme, like the
// pop-ups below, so every theme's 404 gets it.
// =========================================================================
function revealBackLinks() {
  let cameFromThisSite = false;
  try {
    cameFromThisSite = Boolean(document.referrer)
      && new URL(document.referrer).origin === window.location.origin
      && window.history.length > 1;
  } catch (_err) {
    cameFromThisSite = false;   // an unparseable referrer is not this site
  }
  if (!cameFromThisSite) return;
  document.querySelectorAll("[data-back-link]").forEach((link) => {
    link.hidden = false;
    link.addEventListener("click", (event) => {
      event.preventDefault();
      window.history.back();
    });
  });
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", revealBackLinks);
} else {
  revealBackLinks();
}

// =========================================================================
// The header menu stays on one row: what does not fit moves under "More".
//
// Every header draws its links through `chrome_nav_items()`, which marks each item
// `data-nav-index` and appends a hidden "More" item (`data-nav-more`) holding a copy of every
// item (`data-nav-overflow`). Here: show everything, and if the row wraps or spills out of its
// container, show More and hide items from the end until it fits; the copies of the hidden items
// appear in More's dropdown. Re-run when the header's size changes (window, fonts loading, a
// different font in the theme). A collapsed menu (a phone, a drawer) lays its items out as a
// column and is left whole. Keyed on markup, not on a theme.
// =========================================================================
// Every item in the row counts — a theme may draw its account controls in the same list as the
// menu — but only menu items are ever moved.
function navRowFits(ul) {
  const shown = Array.from(ul.children).filter((li) => !li.hidden);
  if (!shown.length) return true;
  // On a second row an item starts below the first one's bottom. Tops are not compared: in a
  // centred row a taller control (a round mode toggle) sits a few pixels off the links' top.
  const firstBottom = shown[0].getBoundingClientRect().bottom;
  if (shown.some((li) => li.getBoundingClientRect().top >= firstBottom - 1)) return false;
  const box = (ul.closest(".navbar-collapse") || ul.parentElement).getBoundingClientRect();
  const row = ul.getBoundingClientRect();
  return row.left >= box.left - 1 && row.right <= box.right + 1;
}

function fitNavMenu(ul) {
  // Lifts the base template's no-wrap hold first, so the row is measured as it really lays
  // out; nothing paints between here and the end of the fit.
  ul.setAttribute("data-nav-fitted", "");
  const items = Array.from(ul.querySelectorAll(":scope > [data-nav-index]"));
  const more = ul.querySelector(":scope > [data-nav-more]");
  if (!more || !items.length) return;
  const copies = Array.from(more.querySelectorAll("[data-nav-overflow]"));
  items.forEach((li) => { li.hidden = false; });
  more.hidden = true;
  copies.forEach((li) => { li.hidden = true; });
  if (getComputedStyle(ul).flexDirection.startsWith("column")) return;
  if (navRowFits(ul)) return;
  more.hidden = false;
  const moved = new Set();
  for (let i = items.length - 1; i > 0 && !navRowFits(ul); i--) {
    items[i].hidden = true;
    moved.add(items[i].dataset.navIndex);
  }
  copies.forEach((li) => { li.hidden = !moved.has(li.dataset.navOverflow); });
}

function fitNavMenus() {
  document.querySelectorAll("[data-nav-more]").forEach((more) => fitNavMenu(more.parentElement));
}

function watchNavMenus() {
  if (!document.querySelector("[data-nav-more]")) return;
  let pending = 0;
  const refit = () => {
    if (pending) return;
    pending = requestAnimationFrame(() => { pending = 0; fitNavMenus(); });
  };
  fitNavMenus();
  window.addEventListener("resize", refit);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(refit);
  window.addEventListener("load", refit);
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", watchNavMenus);
} else {
  watchNavMenus();
}

document.addEventListener("show.bs.modal", (event) => {
  const modal = event.target;
  const tile = event.relatedTarget;
  const picture = modal.querySelector(".gallery-modal-image");
  if (picture && tile) {
    picture.src = tile.dataset.image || "";
    picture.alt = tile.dataset.caption || "";
    const caption = modal.querySelector(".gallery-modal-caption");
    if (caption) caption.textContent = tile.dataset.caption || "";
  }
  modal.querySelectorAll("[data-src]").forEach((player) => {
    player.setAttribute("src", player.dataset.src);
    const video = player.closest("video");
    if (video) { video.load(); video.play().catch(() => {}); }
  });
});

document.addEventListener("hidden.bs.modal", (event) => {
  event.target.querySelectorAll("[data-src]").forEach((player) => {
    player.removeAttribute("src");
    const video = player.closest("video");
    if (video) video.load();
  });
});

// =========================================================================
// WebsiteParallax Component
// Creates parallax scrolling effect on background images
// =========================================================================
// =========================================================================
// WebsiteVideoLoop Component
// Restarts a hero's background video when it ends.
//
// YouTube loops a single video only if you declare it a playlist of itself
// (`loop=1&playlist=<id>`) — and a playlist embed draws a transport over the
// picture, previous / pause / next, even with `controls=0`, because a playlist
// has somewhere to skip to. So a background video cannot be both looping and
// chrome-less through the URL, and the loop is the half that moves here.
//
// Talks to the player with postMessage rather than loading YouTube's IFrame API
// script: the embed already carries `enablejsapi=1`, that is all the API needs,
// and a background video is not worth a third-party script on every page.
//
// Vimeo needs none of this — its `background=1` loops and hides everything in
// one parameter — so this quietly does nothing for a Vimeo iframe.
// =========================================================================
registry.component("WebsiteVideoLoop", function WebsiteVideoLoop({ id }) {
  useEffect(() => {
    const frame = document.getElementById(id);
    if (!frame || !/youtube(-nocookie)?\.com/.test(frame.src || "")) return;

    const send = (func) =>
      frame.contentWindow?.postMessage(
        JSON.stringify({ event: "command", func, args: [] }),
        "*"
      );

    function onMessage(event) {
      if (!/youtube(-nocookie)?\.com$/.test(new URL(event.origin).host.replace(/^www\./, "")))
        return;
      if (event.source !== frame.contentWindow) return;
      let data;
      try {
        data = typeof event.data === "string" ? JSON.parse(event.data) : event.data;
      } catch (e) {
        return; // not ours
      }
      // 0 === ended. Seeking to 0 and playing is what `loop` would have done.
      if (data?.event === "onStateChange" && data.info === 0) {
        frame.contentWindow?.postMessage(
          JSON.stringify({ event: "command", func: "seekTo", args: [0, true] }),
          "*"
        );
        send("playVideo");
      }
    }

    // The player only emits events once a listener has been registered with it.
    function subscribe() {
      frame.contentWindow?.postMessage(
        JSON.stringify({ event: "listening", id }),
        "*"
      );
    }

    window.addEventListener("message", onMessage);
    frame.addEventListener("load", subscribe);
    subscribe(); // already loaded when this island mounts late

    return () => {
      window.removeEventListener("message", onMessage);
      frame.removeEventListener("load", subscribe);
    };
  }, [id]);

  return null;
});

registry.component("WebsiteParallax", function WebsiteParallax({ id, speed = 0.5 }) {
  useEffect(() => {
    const parallaxBg = document.getElementById(id);
    if (!parallaxBg) return;

    const section = parallaxBg.closest(".section-parallax");
    if (!section) return;

    // Clamp speed between 0 and 1
    const parallaxSpeed = Math.max(0, Math.min(1, speed));

    function updateParallax() {
      const rect = section.getBoundingClientRect();
      const windowHeight = window.innerHeight;

      // Only update if section is in viewport
      if (rect.bottom < 0 || rect.top > windowHeight) return;

      // Calculate parallax offset
      // When section top is at window bottom: offset = 0
      // When section top is at window top: offset = negative (image moves up)
      const scrollProgress = (windowHeight - rect.top) / (windowHeight + rect.height);
      const maxOffset = rect.height * parallaxSpeed;
      const offset = -maxOffset * scrollProgress;

      parallaxBg.style.transform = `translateY(${offset}px)`;
    }

    // Initial update
    updateParallax();

    // Update on scroll with requestAnimationFrame for smooth performance
    let ticking = false;

    function onScroll() {
      if (!ticking) {
        requestAnimationFrame(() => {
          updateParallax();
          ticking = false;
        });
        ticking = true;
      }
    }

    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", updateParallax, { passive: true });

    // Cleanup
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", updateParallax);
    };
  }, [id, speed]);

  return null;
});

// =========================================================================
// ThemeToggle Component
// Handles light/dark mode switching with persistence and system preference
// =========================================================================
// Helper to get website-scoped storage key (avoids conflicts between websites and React app)
const getThemeStorageKey = (websiteId) => {
  return websiteId ? `website-${websiteId}-color-scheme` : "website-color-scheme";
};

// Apply a colour scheme to the document. data-theme drives our own --theme-*
// variables; data-bs-theme drives Bootstrap's, whose components ship hardcoded
// light-mode surfaces (accordion active band, list-group, .bg-light, the
// .bg-*-subtle badge tints). Both must move together or those render light on a
// dark page. The pre-paint script in web_base_template.jinja does the same.
const applyColorScheme = (theme) => {
  document.documentElement.setAttribute("data-theme", theme);
  document.documentElement.setAttribute("data-bs-theme", theme);
};

registry.component("ThemeToggle", function ThemeToggle({ defaultMode = "light", websiteId = 0 }) {
  const storageKey = getThemeStorageKey(websiteId);

  const [theme, setTheme] = useState(() => {
    // Check localStorage first (website-specific key)
    const stored = localStorage.getItem(storageKey);
    if (stored === "light" || stored === "dark") {
      return stored;
    }
    // Then check system preference
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    // Fall back to default
    return defaultMode;
  });

  useEffect(() => {
    // Apply theme to document
    applyColorScheme(theme);
    localStorage.setItem(storageKey, theme);

    // Listen for system preference changes
    const mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
    const handleChange = (e) => {
      // Only auto-switch if user hasn't explicitly chosen
      const stored = localStorage.getItem(storageKey);
      if (!stored) {
        setTheme(e.matches ? "dark" : "light");
      }
    };

    mediaQuery.addEventListener("change", handleChange);
    return () => mediaQuery.removeEventListener("change", handleChange);
  }, [theme]);

  const toggle = () => {
    setTheme((current) => (current === "light" ? "dark" : "light"));
  };

  // Render toggle button with sun/moon icons
  return html`
    <button
      onclick=${toggle}
      class="theme-toggle"
      aria-label=${t("Toggle theme")}
      title=${theme === "light" ? t("Switch to dark mode") : t("Switch to light mode")}
    >
      ${theme === "light"
        ? html`<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>`
        : html`<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>`}
    </button>
  `;
});

// =========================================================================
// ThemeInit Component
// Initializes theme on page load (no UI, just applies stored preference)
// =========================================================================
registry.component("ThemeInit", function ThemeInit({ defaultMode = "light", websiteId = 0 }) {
  useEffect(() => {
    // Get website ID from body attribute if not passed as prop
    const wid = websiteId || document.body.dataset.websiteId || 0;
    const storageKey = getThemeStorageKey(wid);

    // A theme with no dark stylesheet cannot be shown dark, so never mark the page dark
    // for one. This mount is created on EVERY page, and it used to apply a stored (or
    // system) preference regardless: a site that once ran a dark-capable theme kept the
    // stored "dark" forever, so after switching to a light-only theme the page still
    // announced itself dark. Nothing in that theme responded — but Bootstrap did, via
    // [data-bs-theme=dark]{color-scheme:dark}, which is what turned the scrollbar and the
    // default form controls dark on a visibly light page.
    if (document.body.dataset.supportsDark === "0") {
      applyColorScheme("light");
      return;
    }

    // Check localStorage first (website-specific key)
    const stored = localStorage.getItem(storageKey);
    let theme = defaultMode;

    if (stored === "light" || stored === "dark") {
      theme = stored;
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      theme = "dark";
    }

    applyColorScheme(theme);
  }, []);

  return null;
});

// Auto-mount ThemeInit to apply theme immediately
if (!document.querySelector('[data-component="ThemeInit"]')) {
  const el = document.createElement("div");
  el.setAttribute("data-component", "ThemeInit");
  el.style.display = "none";
  document.body.appendChild(el);
}

// =========================================================================
// LanguageSelector Component
// Dropdown for switching website language with cookie persistence
// =========================================================================
registry.component("LanguageSelector", function LanguageSelector({ languages = [], currentLanguage = "en" }) {
  const [isOpen, setIsOpen] = useState(false);
  const dropdownRef = useRef(null);

  // Close dropdown when clicking outside
  useEffect(() => {
    function handleClickOutside(e) {
      if (dropdownRef.current && !dropdownRef.current.contains(e.target)) {
        setIsOpen(false);
      }
    }
    document.addEventListener("click", handleClickOutside);
    return () => document.removeEventListener("click", handleClickOutside);
  }, []);

  // Close dropdown on escape key
  useEffect(() => {
    function handleKeyDown(e) {
      if (e.key === "Escape") setIsOpen(false);
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, []);

  async function selectLanguage(langCode) {
    // The server remembers the choice: the cookie for this browser, and — for someone
    // signed in — their account, so it follows them to other devices and their emails.
    try {
      await fetch("/website/language", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code: langCode }),
      });
    } catch (_err) {
      // Offline or blocked: keep the choice for this browser at least.
      const expires = new Date();
      expires.setFullYear(expires.getFullYear() + 1);
      document.cookie = `website_language=${langCode};path=/;expires=${expires.toUTCString()};SameSite=Lax`;
    }
    try { localStorage.setItem("website_language", langCode); } catch (_err) { /* private mode */ }
    // A `?lang=` in the address would outrank the new choice on reload, so drop it.
    const url = new URL(window.location.href);
    url.searchParams.delete("lang");
    window.location.replace(url.toString());
  }

  const currentLang = languages.find(l => l.code === currentLanguage) || { code: currentLanguage, name: currentLanguage };

  return html`
    <div class="language-selector" ref=${dropdownRef} style="position: relative;">
      <button
        class="language-toggle"
        onclick=${() => setIsOpen(!isOpen)}
        aria-expanded=${isOpen}
        aria-haspopup="true"
        title=${t("Select language")}
      >
        <svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/></svg>
        <span class="language-code">${currentLanguage.toUpperCase()}</span>
        <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
      </button>
      ${isOpen && html`
        <ul class="language-dropdown" role="menu">
          ${languages.map(lang => html`
            <li key=${lang.code}>
              <button
                class="language-option ${lang.code === currentLanguage ? 'active' : ''}"
                onclick=${() => selectLanguage(lang.code)}
                role="menuitem"
                lang=${lang.code}
                dir="auto"
                title=${lang.english_name || lang.name}
              >
                ${lang.name}
              </button>
            </li>
          `)}
        </ul>
      `}
    </div>
  `;
});

// =========================================================================
// AdminToolbar Component
// Sticky bottom toolbar for internal users browsing the public website
// Role-based: core_internal sees "Back to App", website_admin sees editing tools,
// ecommerce_manager_group sees product publish controls
// =========================================================================

// Inject toolbar CSS once
let toolbarStylesInjected = false;
function injectToolbarStyles() {
  if (toolbarStylesInjected) return;
  toolbarStylesInjected = true;
  const style = document.createElement("style");
  style.textContent = `
    .ff-toolbar {
      position: fixed;
      /* Stacked by the framework's bottom-chrome registry: 0 on its own, lifted above a
         store's sticky buy bar when the page has one, so admin chrome never covers the
         customer's Add to Cart. */
      bottom: var(--ff-chrome-offset, 0px);
      left: 0;
      right: 0;
      z-index: 9999;
      pointer-events: none;
      padding: 0 16px 12px;
    }
    .ff-toolbar-inner {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      max-width: 960px;
      margin: 0 auto;
      padding: 5px 12px;
      background: rgba(24, 24, 27, 0.92);
      backdrop-filter: blur(16px) saturate(180%);
      -webkit-backdrop-filter: blur(16px) saturate(180%);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 12px;
      box-shadow: 0 8px 32px rgba(0, 0, 0, 0.3), 0 2px 8px rgba(0, 0, 0, 0.15);
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      font-size: 13px;
      color: #e4e4e7;
      pointer-events: auto;
    }
    [data-theme="dark"] .ff-toolbar-inner {
      background: rgba(250, 250, 250, 0.92);
      border-color: rgba(0, 0, 0, 0.08);
      box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12), 0 2px 8px rgba(0, 0, 0, 0.06);
      color: #27272a;
    }
    .ff-toolbar-group {
      display: flex;
      align-items: center;
      gap: 2px;
    }
    .ff-toolbar-sep {
      width: 1px;
      height: 18px;
      background: rgba(255, 255, 255, 0.15);
      margin: 0 4px;
    }
    [data-theme="dark"] .ff-toolbar-sep {
      background: rgba(0, 0, 0, 0.12);
    }
    .ff-toolbar-btn {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 5px 10px;
      background: transparent;
      border: none;
      border-radius: 8px;
      color: inherit;
      cursor: pointer;
      text-decoration: none;
      white-space: nowrap;
      transition: background 0.15s;
      font-size: 13px;
      font-family: inherit;
      line-height: 1;
    }
    .ff-toolbar-btn:hover {
      background: rgba(255, 255, 255, 0.12);
      text-decoration: none;
      color: inherit;
    }
    [data-theme="dark"] .ff-toolbar-btn:hover {
      background: rgba(0, 0, 0, 0.08);
    }
    /* The bar's primary control: inverted against the bar so it reads as THE action. */
    .ff-toolbar-btn-primary,
    .ff-toolbar-btn-primary:hover {
      background: #fafafa;
      color: #18181b;
      font-weight: 600;
    }
    .ff-toolbar-btn-primary:hover {
      background: #ffffff;
      color: #18181b;
    }
    [data-theme="dark"] .ff-toolbar-btn-primary,
    [data-theme="dark"] .ff-toolbar-btn-primary:hover {
      background: #18181b;
      color: #fafafa;
    }
    .ff-toolbar-btn:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }
    .ff-toolbar-btn svg {
      flex-shrink: 0;
    }
    .ff-toolbar-dot {
      display: inline-block;
      width: 8px;
      height: 8px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .ff-toolbar-dot.green { background: #10b981; }
    .ff-toolbar-dot.gray { background: #9ca3af; }
    .ff-toolbar-dot.yellow { background: #f59e0b; }
    .ff-toolbar-dot.red { background: #ef4444; }
    .ff-toolbar-newpage {
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .ff-toolbar-input {
      padding: 4px 8px;
      border: 1px solid rgba(255, 255, 255, 0.2);
      border-radius: 6px;
      font-size: 13px;
      font-family: inherit;
      background: transparent;
      color: inherit;
      width: 150px;
      outline: none;
    }
    [data-theme="dark"] .ff-toolbar-input {
      border-color: rgba(0, 0, 0, 0.15);
    }
    .ff-toolbar-input:focus {
      border-color: var(--theme-primary, #333);
    }
    .ff-toolbar-btn-sm {
      padding: 3px 8px;
      font-size: 12px;
    }
    @media (max-width: 768px) {
      .ff-toolbar-label { display: none; }
      .ff-toolbar-inner { gap: 4px; padding: 5px 8px; }
    }
  `;
  document.head.appendChild(style);
}

// SVG icon helpers (Lucide-style, 16x16)
const ICONS = {
  grid: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="7" height="7" x="3" y="3" rx="1"/><rect width="7" height="7" x="14" y="3" rx="1"/><rect width="7" height="7" x="14" y="14" rx="1"/><rect width="7" height="7" x="3" y="14" rx="1"/></svg>',
  pencil: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/></svg>',
  plus: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14"/><path d="M12 5v14"/></svg>',
  globe: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/></svg>',
  search: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>',
};

registry.component("AdminToolbar", function AdminToolbar() {
  // Read toolbar data from global (injected by server for internal users)
  const data = window.__ffToolbarData;
  if (!data) return null;

  const {
    websiteId,
    userGroups = [],
    pageType,
    pageId,
    published,
    editUrl,
    metaTitle,
    metaDescription,
    hasMultipleLanguages,
    createType,
  } = data;

  const [visible, setVisible] = useState(false);
  const [isPublished, setIsPublished] = useState(published);
  const [publishing, setPublishing] = useState(false);
  const [translating, setTranslating] = useState(false);
  const [showNewPage, setShowNewPage] = useState(false);
  const [newPageName, setNewPageName] = useState("");
  const [creatingPage, setCreatingPage] = useState(false);
  const inputRef = useRef(null);

  // Role checks
  const isWebsiteAdmin = userGroups.includes("website_admin");
  const isEcommerceManager = userGroups.includes("ecommerce_manager_group");
  const canPublish = (pageType === "product") ? isEcommerceManager : isWebsiteAdmin;
  const canEdit = isWebsiteAdmin && editUrl;
  const canTranslate = isWebsiteAdmin && hasMultipleLanguages && (pageType === "page" || pageType === "blog");

  useEffect(() => {
    // Don't show inside iframes (page builder preview pane)
    if (window.self !== window.top) return;
    injectToolbarStyles();
    setVisible(true);
  }, []);

  // The toolbar takes the bottom edge of the viewport, so it claims that space through the
  // framework rather than just sitting there: on a phone the bar spans nearly the full width,
  // and both the live-chat launcher and a store's sticky buy bar were landing on the same
  // pixels. Order 10 puts it ABOVE anything customer-facing (a buy bar claims 0) — this is
  // chrome for internal users, and it must never cover the shopper's price and Add to Cart.
  useEffect(() => {
    if (!visible) return;
    return bottomChrome.claim(document.querySelector(".ff-toolbar"), { order: 10 });
  }, [visible]);

  // Focus new page input when shown
  useEffect(() => {
    if (showNewPage && inputRef.current) {
      inputRef.current.focus();
    }
  }, [showNewPage]);

  if (!visible) return null;

  // SEO status
  function getSeoStatus() {
    const hasTitle = metaTitle && metaTitle.length > 0;
    const hasDesc = metaDescription && metaDescription.length > 0;
    if (hasTitle && hasDesc) return "green";
    if (hasTitle || hasDesc) return "yellow";
    return "red";
  }

  function getSeoTooltip() {
    const hasTitle = metaTitle && metaTitle.length > 0;
    const hasDesc = metaDescription && metaDescription.length > 0;
    if (hasTitle && hasDesc) return t("SEO: Title and description set");
    if (hasTitle) return t("SEO: Missing meta description");
    if (hasDesc) return t("SEO: Missing meta title");
    return t("SEO: Missing title and description");
  }

  // Publish/Unpublish
  const handleTogglePublish = useCallback(async () => {
    if (!pageId) return;
    setPublishing(true);
    try {
      if (pageType === "page") {
        await api.update("WebPage", pageId, { published: !isPublished });
      } else if (pageType === "blog") {
        await api.update("BlogPost", pageId, { status: isPublished ? "Draft" : "Published" });
      } else if (pageType === "product") {
        await api.update("Product", pageId, { website_published: !isPublished });
      }
      const nowPublished = !isPublished;
      setIsPublished(nowPublished);
      if (nowPublished) {
        toast.success(t("Published"));
      } else {
        toast.info(t("Unpublished"));
      }
    } catch (e) {
      toast.error(e.message || t("Failed to update"));
    } finally {
      setPublishing(false);
    }
  }, [pageType, pageId, isPublished]);

  // Translate
  const handleTranslate = useCallback(async () => {
    if (!pageId) return;
    setTranslating(true);
    try {
      const model = pageType === "blog" ? "BlogPost" : "WebPage";
      await api.execute(model, "action_translate_content", { ids: [pageId] });
      toast.success(t("Translation complete"));
    } catch (e) {
      toast.error(e.message || t("Translation failed"));
    } finally {
      setTranslating(false);
    }
  }, [pageType, pageId]);

  // New record of whatever type this part of the site holds (a post under /blog, a page
  // beside a page). Created by the type's own builder_create — the same call the builder's
  // sidebar makes — so "what a new one is" (a draft post, an unpublished page) is decided
  // once, by the model, not re-implemented here.
  const handleCreate = useCallback(async (e) => {
    if (e) e.preventDefault();
    if (!createType || !newPageName.trim()) return;
    setCreatingPage(true);
    try {
      const slug = newPageName.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
      const data = await api.execute(createType.model, "builder_create", {
        args: { website_id: websiteId, name: newPageName.trim(), slug, add_to_menu: false },
      });
      const created = data && data.result;
      if (!created || !created.id) throw new Error(t("Nothing was created."));
      window.location.href = `/app/website/page-builder/${createType.identifier}/${created.id}`;
    } catch (e) {
      toast.error(e.message || t("Could not create it."));
      setCreatingPage(false);
    }
  }, [newPageName, websiteId, createType]);

  const seoStatus = getSeoStatus();
  const seoTooltip = getSeoTooltip();

  return html`
    <div class="ff-toolbar">
      <div class="ff-toolbar-inner">
        <!-- Left: Back to App + Edit + Publish -->
        <div class="ff-toolbar-group">
          <!-- The way back into the app is the one thing every internal user on this page
               needs, so it is the bar's only filled control — a ghost "App" link among
               ghost links was easy to miss. Its label stays visible on narrow screens. -->
          <a href="/app" class="ff-toolbar-btn ff-toolbar-btn-primary" title=${t("Go to Workspace")}>
            <span dangerouslySetInnerHTML=${{ __html: ICONS.grid }} />
            <span>${t("Workspace")}</span>
          </a>
          <span class="ff-toolbar-sep" />

          ${canEdit && html`
            <a href="${editUrl}" class="ff-toolbar-btn" title=${t("Edit in Page Builder")}>
              <span dangerouslySetInnerHTML=${{ __html: ICONS.pencil }} />
              <span class="ff-toolbar-label">${t("Edit")}</span>
            </a>
          `}

          ${canPublish && pageId && html`
            <button
              class="ff-toolbar-btn"
              onclick=${handleTogglePublish}
              disabled=${publishing} aria-busy=${publishing}
              title=${isPublished ? t("Click to unpublish") : t("Click to publish")}
            >
              <span class="ff-toolbar-dot ${isPublished ? 'green' : 'gray'}" />
              <span class="ff-toolbar-label">${publishing ? "..." : isPublished ? t("Published") : t("Unpublished")}</span>
            </button>
          `}
        </div>

        <!-- Right: SEO + Translate + New Page -->
        <div class="ff-toolbar-group">
          ${isWebsiteAdmin && pageId && editUrl && html`
            <a href="${editUrl}?tab=pages" class="ff-toolbar-btn" title="${seoTooltip}">
              <span class="ff-toolbar-dot ${seoStatus}" />
              <span class="ff-toolbar-label">SEO</span>
            </a>
          `}

          ${canTranslate && pageId && html`
            <button
              class="ff-toolbar-btn"
              onclick=${handleTranslate}
              disabled=${translating} aria-busy=${translating}
              title=${t("Translate page content")}
            >
              <span dangerouslySetInnerHTML=${{ __html: ICONS.globe }} />
              <span class="ff-toolbar-label">${translating ? "..." : t("Translate")}</span>
            </button>
          `}

          ${isWebsiteAdmin && createType && html`
            ${showNewPage ? html`
              <form class="ff-toolbar-newpage" onsubmit=${handleCreate}>
                <input
                  ref=${inputRef}
                  type="text"
                  class="ff-toolbar-input"
                  placeholder=${t("{type} name...", { type: t(createType.name) })}
                  value=${newPageName}
                  oninput=${(e) => setNewPageName(e.target.value)}
                  disabled=${creatingPage}
                />
                <button type="submit" class="ff-toolbar-btn ff-toolbar-btn-sm" disabled=${creatingPage || !newPageName.trim()} aria-busy=${creatingPage}>
                  ${creatingPage ? "..." : t("Create")}
                </button>
                <button type="button" class="ff-toolbar-btn ff-toolbar-btn-sm" onclick=${() => { setShowNewPage(false); setNewPageName(""); }}>
                  ${t("Cancel")}
                </button>
              </form>
            ` : html`
              <button class="ff-toolbar-btn" onclick=${() => setShowNewPage(true)} title=${t("New {type}", { type: t(createType.name) })}>
                <span dangerouslySetInnerHTML=${{ __html: ICONS.plus }} />
                <span class="ff-toolbar-label">${t("New {type}", { type: t(createType.name) })}</span>
              </button>
            `}
          `}
        </div>
      </div>
    </div>
  `;
});

// Auto-mount AdminToolbar if toolbar data is present (internal user on public website)
if (window.__ffToolbarData && !document.querySelector('[data-component="AdminToolbar"]')) {
  const el = document.createElement("div");
  el.setAttribute("data-component", "AdminToolbar");
  document.body.appendChild(el);
}

// =========================================================================
// ContactForm Component
// Full island for the builder Contact section: renders the (dynamic, builder-
// configured) fields from props, embeds the ALTCHA captcha island, and owns the
// submit — posting through the framework `api` and reporting via `toast`. Field
// labels/placeholders/options are translated client-side with the framework `t`
// (English-as-key, via window.__ffTranslations), matching the backend `t()`.
// =========================================================================
registry.component("ContactForm", function ContactForm({ sectionId, fields = [], buttonText = "Send Message" }) {
  // A builder-added field carries the repeater's generated `_id`; fall back to it
  // so every input has a stable submission key even before `id` is assigned.
  const keyOf = (f) => f.id || f._id;

  const [values, setValues] = useState({});
  const [altcha, setAltcha] = useState("");
  const [nonce, setNonce] = useState(0);   // bump to re-solve the single-use proof
  const [busy, setBusy] = useState(false);

  const setVal = (key, v) => setValues((prev) => ({ ...prev, [key]: v }));

  async function onSubmit(e) {
    e.preventDefault();
    if (!altcha) {
      toast.warning(t("Please wait for the verification to complete."));
      return;
    }
    setBusy(true);
    try {
      const result = await api.request("/website/contact/submit", {
        method: "POST",
        body: { section_id: sectionId, fields: values, altcha },
      });
      if (result && result.success) {
        toast.success(result.message || t("Thanks — your message has been sent."));
        setValues({});
      } else {
        toast.error((result && result.message) || t("Your message could not be sent."));
      }
    } catch (err) {
      toast.error(err.message || t("An error occurred. Please try again."));
    } finally {
      setBusy(false);
      // The server consumes the single-use ALTCHA proof on every submit, so drop
      // the spent token and re-solve a fresh one before the next attempt.
      setAltcha("");
      setNonce((n) => n + 1);
    }
  }

  function renderField(f) {
    const key = keyOf(f);
    const id = `${key}-${sectionId}`;
    const required = !!f.required;
    const placeholder = f.placeholder ? t(f.placeholder) : undefined;
    const val = values[key] || "";
    const colClass = f.width === "half" ? "col-md-6" : "col-12";

    let input;
    if (f.type === "textarea") {
      input = html`<textarea class="form-control" id=${id} name=${key} rows=${f.rows || 5}
                     required=${required} placeholder=${placeholder}
                     value=${val} onInput=${(e) => setVal(key, e.target.value)}></textarea>`;
    } else if (f.type === "select") {
      // Options may be a newline-separated string (builder) or a list (seed data).
      const opts = typeof f.options === "string" ? f.options.split("\n") : (f.options || []);
      input = html`
        <select class="form-select" id=${id} name=${key} required=${required}
                value=${val} onChange=${(e) => setVal(key, e.target.value)}>
          <option value="">${t(f.placeholder || "Select...")}</option>
          ${opts.map((o) => (o || "").trim()).filter(Boolean).map((o) => html`<option key=${o} value=${o}>${t(o)}</option>`)}
        </select>`;
    } else {
      const type = f.type === "email" || f.type === "tel" ? f.type : "text";
      input = html`<input type=${type} class="form-control" id=${id} name=${key}
                     required=${required} placeholder=${placeholder}
                     value=${val} onInput=${(e) => setVal(key, e.target.value)} />`;
    }

    return html`
      <div class=${colClass} key=${key}>
        <label for=${id} class="form-label">${t(f.label)}${required ? " *" : ""}</label>
        ${input}
      </div>`;
  }

  return html`
    <form class="contact-form" onSubmit=${onSubmit}>
      <div class="row g-3">
        ${fields.map(renderField)}
        <div class="col-12">
          <${registry.component("Altcha")} onVerified=${setAltcha} nonce=${nonce} />
        </div>
        <div class="col-12">
          <button type="submit" class="btn btn-primary btn-lg" disabled=${busy} aria-busy=${busy}>
            ${busy ? t("Sending...") : t(buttonText)}
          </button>
        </div>
      </div>
    </form>
  `;
});

// =========================================================================
// Page counter — the Website app's Traffic figures.
//
// One call per page view to /website/traffic. On the first page of a browser tab it also sends
// where the visit came from: the landing page, the referring site and any utm_ tags. That memory
// lives in this TAB only (sessionStorage): never a cookie, gone when the tab closes, sent only to
// this site. No identity is stored or sent — the server counts unique visitors with a hash that
// changes every day (see the Website app's traffic model).
//
// `window.ffVisit.attribution()` hands the same memory to a form that records something the
// visitor did (a demo request, a sign-up), so that record and the Traffic screen agree on the
// visit's source.
// =========================================================================
(function countPageView() {
  const KEY = 'ff_visit_source';
  const read = () => {
    try { return JSON.parse(window.sessionStorage.getItem(KEY) || 'null'); } catch (e) { return null; }
  };
  let source = null;
  window.ffVisit = { attribution: () => source || read() };

  try {
    const path = window.location.pathname || '/';
    if (/^\/(app|web|api|auth|portal|login|logout|filestore)(\/|$)/.test(path)) return;
    // Automated browsers (tests, scrapers driving Chrome) say so; they are not visitors.
    if (navigator.webdriver) return;
    // The page builder previews the site inside its own frame — that is the owner editing.
    if (window.self !== window.top) return;

    source = read();
    let first = false;
    if (!source) {
      const query = new URLSearchParams(window.location.search);
      source = {
        landing: path,
        ref: document.referrer || '',
        src: query.get('utm_source') || '',
        med: query.get('utm_medium') || '',
        cmp: query.get('utm_campaign') || '',
      };
      first = true;
      try { window.sessionStorage.setItem(KEY, JSON.stringify(source)); } catch (e) { /* private mode */ }
    }

    const body = JSON.stringify(Object.assign({ path, first }, first ? source : {}));
    if (navigator.sendBeacon) {
      navigator.sendBeacon('/website/traffic', new Blob([body], { type: 'application/json' }));
    } else {
      fetch('/website/traffic', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body, keepalive: true }).catch(() => {});
    }
  } catch (e) { /* counting must never break a page */ }
})();
