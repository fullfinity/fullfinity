/**
 * Business Theme - Main JavaScript
 * Fullfinity Website Builder
 *
 * Uses the Fullfinity Preact framework for:
 * - Navbar scroll effect (sticky with shadow)
 * - Smooth scroll for anchor links
 * - Scroll-triggered animations
 */

(function() {
  // Wait for fullfinity framework to be available
  function initBusinessTheme() {
    const { registry, useEffect, useRef, useState, html } = window.fullfinity;

    // =========================================================================
    // NavbarScrollEffect Component
    // Adds 'scrolled' class to navbar when user scrolls down
    // =========================================================================
    registry.component("BusinessThemeNavbarEffect", function BusinessThemeNavbarEffect() {
      useEffect(() => {
        const navbar = document.querySelector(".navbar");
        if (!navbar) return;

        function handleScroll() {
          if (window.scrollY > 50) {
            navbar.classList.add("scrolled");
          } else {
            navbar.classList.remove("scrolled");
          }
        }

        // Run immediately to set initial state
        handleScroll();

        // Add scroll listener
        window.addEventListener("scroll", handleScroll, { passive: true });

        // Cleanup on unmount
        return () => {
          window.removeEventListener("scroll", handleScroll);
        };
      }, []);

      // This component doesn't render anything visible
      return null;
    });

    // =========================================================================
    // SmoothScroll Component
    // Handles smooth scrolling for anchor links
    // =========================================================================
    registry.component("BusinessThemeSmoothScroll", function BusinessThemeSmoothScroll() {
      useEffect(() => {
        function handleClick(e) {
          const anchor = e.target.closest('a[href^="#"]');
          if (!anchor) return;

          const targetId = anchor.getAttribute("href");
          if (targetId === "#") return;

          const target = document.querySelector(targetId);
          if (target) {
            e.preventDefault();
            target.scrollIntoView({
              behavior: "smooth",
              block: "start",
            });
          }
        }

        document.addEventListener("click", handleClick);

        return () => {
          document.removeEventListener("click", handleClick);
        };
      }, []);

      return null;
    });

    // =========================================================================
    // ScrollAnimation Component
    // Adds 'animated' class to elements with data-animate when they enter viewport
    // =========================================================================
    registry.component("BusinessThemeScrollAnimation", function BusinessThemeScrollAnimation() {
      useEffect(() => {
        const animatedElements = document.querySelectorAll("[data-animate]");
        if (animatedElements.length === 0 || !("IntersectionObserver" in window)) {
          return;
        }

        const observer = new IntersectionObserver(
          (entries) => {
            entries.forEach((entry) => {
              if (entry.isIntersecting) {
                entry.target.classList.add("animated");
                observer.unobserve(entry.target);
              }
            });
          },
          {
            threshold: 0.1,
            rootMargin: "0px 0px -50px 0px",
          }
        );

        animatedElements.forEach((el) => observer.observe(el));

        return () => {
          observer.disconnect();
        };
      }, []);

      return null;
    });

    // =========================================================================
    // Auto-mount theme components
    // =========================================================================
    function mountThemeComponents() {
      // Create mount points for our components if they don't exist
      const componentNames = [
        "BusinessThemeNavbarEffect",
        "BusinessThemeSmoothScroll",
        "BusinessThemeScrollAnimation",
      ];

      componentNames.forEach((name) => {
        const selector = `[data-component="${name}"]`;
        if (!document.querySelector(selector)) {
          const el = document.createElement("div");
          el.setAttribute("data-component", name);
          el.style.display = "none";
          document.body.appendChild(el);
        }
      });

      console.log("[Business Theme] Components registered and mounted");
    }

    // Mount immediately
    mountThemeComponents();
  }

  // Initialize when fullfinity framework is ready
  function waitForFramework() {
    if (window.fullfinity && window.fullfinity.registry) {
      initBusinessTheme();
    } else {
      // Framework not loaded yet, wait and retry
      setTimeout(waitForFramework, 50);
    }
  }

  // Start initialization
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", waitForFramework);
  } else {
    waitForFramework();
  }
})();
