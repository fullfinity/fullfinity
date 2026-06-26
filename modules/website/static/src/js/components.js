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
  useState,
  useEffect,
  useRef,
  useCallback,
  html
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
// WebsiteParallax Component
// Creates parallax scrolling effect on background images
// =========================================================================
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
    document.documentElement.setAttribute("data-theme", theme);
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
    setTheme((t) => (t === "light" ? "dark" : "light"));
  };

  // Render toggle button with sun/moon icons
  return html`
    <button
      onclick=${toggle}
      class="theme-toggle"
      aria-label="Toggle theme"
      title=${theme === "light" ? "Switch to dark mode" : "Switch to light mode"}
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

    // Check localStorage first (website-specific key)
    const stored = localStorage.getItem(storageKey);
    let theme = defaultMode;

    if (stored === "light" || stored === "dark") {
      theme = stored;
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      theme = "dark";
    }

    document.documentElement.setAttribute("data-theme", theme);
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

  function selectLanguage(langCode) {
    // Set cookie with 1 year expiry
    const expires = new Date();
    expires.setFullYear(expires.getFullYear() + 1);
    document.cookie = `website_language=${langCode};path=/;expires=${expires.toUTCString()};SameSite=Lax`;
    // Also store in localStorage
    localStorage.setItem("website_language", langCode);
    // Reload page to apply new language
    window.location.reload();
  }

  const currentLang = languages.find(l => l.code === currentLanguage) || { code: currentLanguage, name: currentLanguage };

  return html`
    <div class="language-selector" ref=${dropdownRef} style="position: relative;">
      <button
        class="language-toggle"
        onclick=${() => setIsOpen(!isOpen)}
        aria-expanded=${isOpen}
        aria-haspopup="true"
        title="Select language"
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
      bottom: 0;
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
    .ff-toolbar-toast-container {
      position: fixed;
      top: 16px;
      right: 16px;
      z-index: 10000;
      display: flex;
      flex-direction: column;
      gap: 8px;
      pointer-events: none;
    }
    .ff-toolbar-toast {
      padding: 10px 16px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 500;
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.15);
      animation: ff-toolbar-toast-in 0.25s ease, ff-toolbar-toast-out 0.2s ease 2.5s forwards;
    }
    .ff-toolbar-toast.success {
      background: #10b981;
      color: white;
    }
    .ff-toolbar-toast.unpublished {
      background: #ef4444;
      color: white;
    }
    .ff-toolbar-toast.error {
      background: #ef4444;
      color: white;
    }
    @keyframes ff-toolbar-toast-in {
      from { opacity: 0; transform: translateY(-8px); }
      to { opacity: 1; transform: translateY(0); }
    }
    @keyframes ff-toolbar-toast-out {
      from { opacity: 1; }
      to { opacity: 0; }
    }
    @media (max-width: 768px) {
      .ff-toolbar-label { display: none; }
      .ff-toolbar-inner { gap: 4px; padding: 5px 8px; }
    }
  `;
  document.head.appendChild(style);
}

// Simple toast notification for toolbar actions
let _toastContainer = null;
function showToolbarToast(message, type = "success") {
  if (!_toastContainer) {
    _toastContainer = document.createElement("div");
    _toastContainer.className = "ff-toolbar-toast-container";
    document.body.appendChild(_toastContainer);
  }
  const el = document.createElement("div");
  el.className = `ff-toolbar-toast ${type}`;
  el.textContent = message;
  _toastContainer.appendChild(el);
  setTimeout(() => el.remove(), 3000);
}

// SVG icon helpers (Lucide-style, 16x16)
const ICONS = {
  arrowLeft: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m12 19-7-7 7-7"/><path d="M19 12H5"/></svg>',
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
    if (hasTitle && hasDesc) return "SEO: Title and description set";
    if (hasTitle) return "SEO: Missing meta description";
    if (hasDesc) return "SEO: Missing meta title";
    return "SEO: Missing title and description";
  }

  // API helpers
  async function apiUpdate(model, id, data) {
    const res = await fetch(`/api/update/${model}/${id}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(data),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Request failed");
    }
    return res.json();
  }

  async function apiExecute(model, method, ids) {
    const res = await fetch(`/api/execute/${model}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ ids }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Request failed");
    }
    return res.json();
  }

  async function apiCreate(model, data) {
    const res = await fetch(`/api/create/${model}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(data),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || "Request failed");
    }
    return res.json();
  }

  // Publish/Unpublish
  const handleTogglePublish = useCallback(async () => {
    if (!pageId) return;
    setPublishing(true);
    try {
      if (pageType === "page") {
        await apiUpdate("WebPage", pageId, { published: !isPublished });
      } else if (pageType === "blog") {
        await apiUpdate("BlogPost", pageId, { status: isPublished ? "Draft" : "Published" });
      } else if (pageType === "product") {
        await apiUpdate("Product", pageId, { website_published: !isPublished });
      }
      const nowPublished = !isPublished;
      setIsPublished(nowPublished);
      showToolbarToast(nowPublished ? "Published" : "Unpublished", nowPublished ? "success" : "unpublished");
    } catch (e) {
      showToolbarToast(e.message || "Failed to update", "error");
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
      await apiExecute(model, "action_translate_content", [pageId]);
      showToolbarToast("Translation complete");
    } catch (e) {
      showToolbarToast(e.message || "Translation failed", "error");
    } finally {
      setTranslating(false);
    }
  }, [pageType, pageId]);

  // New page
  const handleCreatePage = useCallback(async (e) => {
    if (e) e.preventDefault();
    if (!newPageName.trim()) return;
    setCreatingPage(true);
    try {
      const slug = newPageName.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
      const data = await apiCreate("WebPage", {
        name: newPageName.trim(),
        slug: slug,
        website: websiteId,
        published: false,
      });
      const newId = data.id || (data.records && data.records[0] && data.records[0].id);
      if (newId) {
        window.location.href = `/app/website/page-builder/${newId}`;
      }
    } catch (e) {
      showToolbarToast(e.message || "Failed to create page", "error");
      setCreatingPage(false);
    }
  }, [newPageName, websiteId]);

  const seoStatus = getSeoStatus();
  const seoTooltip = getSeoTooltip();

  return html`
    <div class="ff-toolbar">
      <div class="ff-toolbar-inner">
        <!-- Left: Back to App + Edit + Publish -->
        <div class="ff-toolbar-group">
          <a href="/app" class="ff-toolbar-btn" title="Back to App">
            <span dangerouslySetInnerHTML=${{ __html: ICONS.arrowLeft }} />
            <span class="ff-toolbar-label">App</span>
          </a>

          ${canEdit && html`
            <a href="${editUrl}" class="ff-toolbar-btn" title="Edit in Page Builder">
              <span dangerouslySetInnerHTML=${{ __html: ICONS.pencil }} />
              <span class="ff-toolbar-label">Edit</span>
            </a>
          `}

          ${canPublish && pageId && html`
            <button
              class="ff-toolbar-btn"
              onclick=${handleTogglePublish}
              disabled=${publishing}
              title=${isPublished ? "Click to unpublish" : "Click to publish"}
            >
              <span class="ff-toolbar-dot ${isPublished ? 'green' : 'gray'}" />
              <span class="ff-toolbar-label">${publishing ? "..." : isPublished ? "Published" : "Unpublished"}</span>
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
              disabled=${translating}
              title="Translate page content"
            >
              <span dangerouslySetInnerHTML=${{ __html: ICONS.globe }} />
              <span class="ff-toolbar-label">${translating ? "..." : "Translate"}</span>
            </button>
          `}

          ${isWebsiteAdmin && html`
            ${showNewPage ? html`
              <form class="ff-toolbar-newpage" onsubmit=${handleCreatePage}>
                <input
                  ref=${inputRef}
                  type="text"
                  class="ff-toolbar-input"
                  placeholder="Page name..."
                  value=${newPageName}
                  oninput=${(e) => setNewPageName(e.target.value)}
                  disabled=${creatingPage}
                />
                <button type="submit" class="ff-toolbar-btn ff-toolbar-btn-sm" disabled=${creatingPage || !newPageName.trim()}>
                  ${creatingPage ? "..." : "Create"}
                </button>
                <button type="button" class="ff-toolbar-btn ff-toolbar-btn-sm" onclick=${() => { setShowNewPage(false); setNewPageName(""); }}>
                  Cancel
                </button>
              </form>
            ` : html`
              <button class="ff-toolbar-btn" onclick=${() => setShowNewPage(true)} title="Create new page">
                <span dangerouslySetInnerHTML=${{ __html: ICONS.plus }} />
                <span class="ff-toolbar-label">New Page</span>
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
