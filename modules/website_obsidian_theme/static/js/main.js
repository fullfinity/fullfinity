/**
 * Obsidian Theme - JavaScript Components
 * Uses the Fullfinity Preact Framework
 * Dark, minimalistic, elegant interactions
 */

(function() {
    'use strict';

    // Guard against double initialization
    if (window.__obsidianThemeInitialized) {
        return;
    }
    window.__obsidianThemeInitialized = true;

    function initTheme() {
        if (!window.fullfinity) {
            setTimeout(initTheme, 50);
            return;
        }

        const { registry, useEffect, useRef, useState, html } = window.fullfinity;

        /**
         * ObsidianThemeNavbarEffect
         * Handles navbar scroll detection with glassmorphism transition
         */
        registry.component('ObsidianThemeNavbarEffect', function ObsidianThemeNavbarEffect() {
            useEffect(() => {
                const navbar = document.querySelector('.navbar');
                if (!navbar) return;

                let ticking = false;
                let lastScrollY = 0;

                const updateNavbar = () => {
                    const scrollY = window.scrollY;

                    if (scrollY > 20) {
                        navbar.classList.add('scrolled');
                    } else {
                        navbar.classList.remove('scrolled');
                    }

                    lastScrollY = scrollY;
                    ticking = false;
                };

                const onScroll = () => {
                    if (!ticking) {
                        requestAnimationFrame(updateNavbar);
                        ticking = true;
                    }
                };

                // Initial check
                updateNavbar();

                window.addEventListener('scroll', onScroll, { passive: true });

                return () => {
                    window.removeEventListener('scroll', onScroll);
                };
            }, []);

            return null;
        });

        /**
         * ObsidianThemeSmoothScroll
         * Handles smooth scrolling for anchor links
         */
        registry.component('ObsidianThemeSmoothScroll', function ObsidianThemeSmoothScroll() {
            useEffect(() => {
                const handleClick = (e) => {
                    const target = e.target.closest('a[href^="#"]');
                    if (!target) return;

                    const href = target.getAttribute('href');
                    if (!href || href === '#') return;

                    const element = document.querySelector(href);
                    if (!element) return;

                    e.preventDefault();

                    const navbar = document.querySelector('.navbar');
                    const navbarHeight = navbar ? navbar.offsetHeight : 0;

                    const elementPosition = element.getBoundingClientRect().top;
                    const offsetPosition = elementPosition + window.pageYOffset - navbarHeight - 20;

                    window.scrollTo({
                        top: offsetPosition,
                        behavior: 'smooth'
                    });
                };

                document.addEventListener('click', handleClick);

                return () => {
                    document.removeEventListener('click', handleClick);
                };
            }, []);

            return null;
        });

        /**
         * ObsidianThemeScrollAnimation
         * Triggers subtle fade-in transitions when elements enter viewport
         *
         * This is a no-op component - animation is handled directly below
         * to avoid Preact component lifecycle timing issues.
         */
        registry.component('ObsidianThemeScrollAnimation', function ObsidianThemeScrollAnimation() {
            return null;
        });

        /**
         * ObsidianThemePricingToggle
         * Handles monthly/yearly pricing toggle
         */
        registry.component('ObsidianThemePricingToggle', function ObsidianThemePricingToggle() {
            useEffect(() => {
                const toggle = document.querySelector('.pricing-toggle-switch');
                if (!toggle) return;

                const handleToggle = () => {
                    const isYearly = toggle.checked;
                    const monthlyLabels = document.querySelectorAll('.pricing-toggle-label[data-period="monthly"]');
                    const yearlyLabels = document.querySelectorAll('.pricing-toggle-label[data-period="yearly"]');
                    const monthlyPrices = document.querySelectorAll('[data-price-monthly]');
                    const yearlyPrices = document.querySelectorAll('[data-price-yearly]');

                    monthlyLabels.forEach(el => el.classList.toggle('active', !isYearly));
                    yearlyLabels.forEach(el => el.classList.toggle('active', isYearly));

                    monthlyPrices.forEach(el => {
                        el.style.display = isYearly ? 'none' : 'block';
                    });
                    yearlyPrices.forEach(el => {
                        el.style.display = isYearly ? 'block' : 'none';
                    });
                };

                toggle.addEventListener('change', handleToggle);

                // Initial state
                handleToggle();

                return () => {
                    toggle.removeEventListener('change', handleToggle);
                };
            }, []);

            return null;
        });

        /**
         * ObsidianThemeMobileMenu
         * Handles mobile menu behavior
         */
        registry.component('ObsidianThemeMobileMenu', function ObsidianThemeMobileMenu() {
            useEffect(() => {
                const navbarCollapse = document.querySelector('.navbar-collapse');
                const navbarToggler = document.querySelector('.navbar-toggler');
                if (!navbarCollapse || !navbarToggler) return;

                // Close menu when clicking a link
                const handleLinkClick = (e) => {
                    // A link that NAVIGATES closes the menu; a control that opens something
                    // inside it does not. The account, language and theme controls are all
                    // `.nav-link`s that toggle a dropdown, so closing on any nav-link click
                    // shut the whole menu the instant you tapped "Admin" — the submenu opened
                    // and vanished with its parent in the same frame.
                    const control = e.target.closest(
                        '.dropdown-toggle, [data-bs-toggle], .language-selector, .theme-toggle'
                    );
                    if (control) return;
                    if (e.target.closest('.nav-link') && navbarCollapse.classList.contains('show')) {
                        const bsCollapse = window.bootstrap?.Collapse?.getInstance(navbarCollapse);
                        if (bsCollapse) {
                            bsCollapse.hide();
                        }
                    }
                };

                // Close menu when clicking outside
                const handleOutsideClick = (e) => {
                    if (
                        navbarCollapse.classList.contains('show') &&
                        !navbarCollapse.contains(e.target) &&
                        !navbarToggler.contains(e.target)
                    ) {
                        const bsCollapse = window.bootstrap?.Collapse?.getInstance(navbarCollapse);
                        if (bsCollapse) {
                            bsCollapse.hide();
                        }
                    }
                };

                document.addEventListener('click', handleLinkClick);
                document.addEventListener('click', handleOutsideClick);

                return () => {
                    document.removeEventListener('click', handleLinkClick);
                    document.removeEventListener('click', handleOutsideClick);
                };
            }, []);

            return null;
        });

        /**
         * ObsidianThemeCountUp
         * Animates numbers counting up when visible
         */
        registry.component('ObsidianThemeCountUp', function ObsidianThemeCountUp() {
            useEffect(() => {
                if (!('IntersectionObserver' in window)) return;

                const countElements = document.querySelectorAll('[data-count-to]');
                if (!countElements.length) return;

                const animateCount = (element) => {
                    const target = parseInt(element.getAttribute('data-count-to'), 10);
                    const duration = parseInt(element.getAttribute('data-count-duration') || '2000', 10);
                    const suffix = element.getAttribute('data-count-suffix') || '';
                    const prefix = element.getAttribute('data-count-prefix') || '';

                    let startTime = null;
                    const startValue = 0;

                    const easeOutQuart = (t) => 1 - Math.pow(1 - t, 4);

                    const updateCount = (currentTime) => {
                        if (!startTime) startTime = currentTime;
                        const elapsed = currentTime - startTime;
                        const progress = Math.min(elapsed / duration, 1);
                        const easedProgress = easeOutQuart(progress);
                        const currentValue = Math.round(startValue + (target - startValue) * easedProgress);

                        element.textContent = prefix + currentValue.toLocaleString(window.__ffLocale || undefined) + suffix;

                        if (progress < 1) {
                            requestAnimationFrame(updateCount);
                        }
                    };

                    requestAnimationFrame(updateCount);
                };

                const observer = new IntersectionObserver((entries) => {
                    entries.forEach(entry => {
                        if (entry.isIntersecting) {
                            animateCount(entry.target);
                            observer.unobserve(entry.target);
                        }
                    });
                }, {
                    threshold: 0.5
                });

                countElements.forEach(el => observer.observe(el));

                return () => {
                    observer.disconnect();
                };
            }, []);

            return null;
        });

        /**
         * ObsidianThemeGlowEffect
         * Adds subtle glow effect following cursor on cards
         */
        registry.component('ObsidianThemeGlowEffect', function ObsidianThemeGlowEffect() {
            useEffect(() => {
                const cards = document.querySelectorAll('.feature-card, .pricing-card, .testimonial-card');
                if (!cards.length) return;

                const handleMouseMove = (e) => {
                    const card = e.currentTarget;
                    const rect = card.getBoundingClientRect();
                    const x = e.clientX - rect.left;
                    const y = e.clientY - rect.top;

                    card.style.setProperty('--mouse-x', `${x}px`);
                    card.style.setProperty('--mouse-y', `${y}px`);
                };

                cards.forEach(card => {
                    card.addEventListener('mousemove', handleMouseMove);
                });

                return () => {
                    cards.forEach(card => {
                        card.removeEventListener('mousemove', handleMouseMove);
                    });
                };
            }, []);

            return null;
        });

        // Auto-mount theme components
        const componentNames = [
            'ObsidianThemeNavbarEffect',
            'ObsidianThemeSmoothScroll',
            'ObsidianThemeScrollAnimation',
            'ObsidianThemePricingToggle',
            'ObsidianThemeMobileMenu',
            'ObsidianThemeCountUp',
            'ObsidianThemeGlowEffect'
        ];

        const mountComponents = () => {
            componentNames.forEach(name => {
                if (!document.querySelector(`[data-component="${name}"]`)) {
                    const el = document.createElement('div');
                    el.setAttribute('data-component', name);
                    el.style.display = 'none';
                    document.body.appendChild(el);
                }
            });
        };

        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', mountComponents);
        } else {
            mountComponents();
        }

    }

    /**
     * Scroll Animation Setup
     * Simply adds 'animate-in' class when elements enter viewport.
     * CSS handles all animation via @keyframes.
     */
    function initScrollAnimations() {
        // Skip in iframe context (preview)
        if (window.self !== window.top) {
            return;
        }

        // Skip if already initialized
        if (window.__obsidianAnimationsInitialized) {
            return;
        }
        window.__obsidianAnimationsInitialized = true;

        const elements = document.querySelectorAll('[data-animate]');
        if (!elements.length) {
            return;
        }

        // Handle elements that already have animate-in (bfcache restoration)
        elements.forEach((el) => {
            if (el.classList.contains('animate-in')) {
                return; // Already animated
            }
        });

        if (!('IntersectionObserver' in window)) {
            // Fallback: animate all immediately
            elements.forEach(el => el.classList.add('animate-in'));
            return;
        }

        // Set up observer - just add class when visible
        const observer = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
                if (entry.isIntersecting) {
                    entry.target.classList.add('animate-in');
                    observer.unobserve(entry.target);
                }
            });
        }, {
            threshold: 0.1,
            rootMargin: '0px 0px -40px 0px'
        });

        elements.forEach(el => observer.observe(el));
    }

    // Handle bfcache restoration - ensure elements are visible
    window.addEventListener('pageshow', (event) => {
        if (event.persisted) {
            document.querySelectorAll('[data-animate]').forEach(el => {
                el.classList.add('animate-in');
            });
        }
    });

    // Start initialization
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => {
            initTheme();
            initScrollAnimations();
        });
    } else {
        initTheme();
        initScrollAnimations();
    }
})();
