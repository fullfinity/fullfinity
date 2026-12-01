/**
 * Boxy theme behaviour.
 *
 * Deliberately small: this theme's character is CSS (square edges, 2px rules, hard offset
 * shadows), not motion. Two things only — a scroll marker on the navbar and the reveal
 * animation every shipped theme provides.
 */
(function () {
  "use strict";

  // Mark the navbar once the page has moved. NOTE: the theme's CSS must not change the
  // navbar's PADDING on this class — resizing the header shifts every control inside it as
  // you scroll, which reads as jitter around the account icon.
  function initScrollState() {
    var navbar = document.querySelector(".navbar");
    if (!navbar) return;
    function sync() {
      navbar.classList.toggle("scrolled", window.scrollY > 20);
    }
    sync();
    window.addEventListener("scroll", sync, { passive: true });
  }

  // Reveal on enter. Elements start hidden via CSS only when html.js-animate is set, so a
  // no-JS or reduced-motion visitor sees the content immediately rather than a blank page.
  function initReveal() {
    var targets = document.querySelectorAll("[data-animate]");
    if (!targets.length) return;

    if (!("IntersectionObserver" in window) ||
        window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      targets.forEach(function (el) { el.classList.add("animated"); });
      return;
    }

    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        var delay = parseInt(entry.target.dataset.animateDelay || "0", 10);
        setTimeout(function () { entry.target.classList.add("animated"); }, delay);
        observer.unobserve(entry.target);
      });
    }, { threshold: 0.1, rootMargin: "0px 0px -40px 0px" });

    targets.forEach(function (el) { observer.observe(el); });
  }

  function init() {
    initScrollState();
    initReveal();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
