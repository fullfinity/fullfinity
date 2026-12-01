/**
 * Crisp Theme - JavaScript Components
 * Uses the Fullfinity Preact Framework
 */

(function() {
    'use strict';

    function initTheme() {
        if (!window.fullfinity) {
            setTimeout(initTheme, 50);
            return;
        }

        const { registry, useEffect, useRef, useState, html } = window.fullfinity;

        /**
         * CrispThemeNavbarEffect
         * Handles navbar scroll detection and style changes
         */
        registry.component('CrispThemeNavbarEffect', function CrispThemeNavbarEffect() {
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
         * CrispThemeSmoothScroll
         * Handles smooth scrolling for anchor links
         */
        registry.component('CrispThemeSmoothScroll', function CrispThemeSmoothScroll() {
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
         * CrispThemeScrollAnimation
         * Triggers animations when elements enter viewport
         */
        registry.component('CrispThemeScrollAnimation', function CrispThemeScrollAnimation() {
            useEffect(() => {
                if (!('IntersectionObserver' in window)) {
                    // Fallback: show all elements immediately
                    document.querySelectorAll('[data-animate]').forEach(el => {
                        el.classList.add('animated');
                    });
                    return;
                }

                const observer = new IntersectionObserver((entries) => {
                    entries.forEach(entry => {
                        if (entry.isIntersecting) {
                            entry.target.classList.add('animated');
                            observer.unobserve(entry.target);
                        }
                    });
                }, {
                    threshold: 0.1,
                    rootMargin: '0px 0px -40px 0px'
                });

                const elements = document.querySelectorAll('[data-animate]');
                elements.forEach(el => observer.observe(el));

                return () => {
                    observer.disconnect();
                };
            }, []);

            return null;
        });

        /**
         * CrispThemePricingToggle
         * Handles monthly/yearly pricing toggle
         */
        registry.component('CrispThemePricingToggle', function CrispThemePricingToggle() {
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
         * CrispThemeMobileMenu
         * Handles mobile menu behavior
         */
        registry.component('CrispThemeMobileMenu', function CrispThemeMobileMenu() {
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
         * CrispThemeCountUp
         * Animates numbers counting up when visible
         */
        registry.component('CrispThemeCountUp', function CrispThemeCountUp() {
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

        // Auto-mount theme components
        const componentNames = [
            'CrispThemeNavbarEffect',
            'CrispThemeSmoothScroll',
            'CrispThemeScrollAnimation',
            'CrispThemePricingToggle',
            'CrispThemeMobileMenu',
            'CrispThemeCountUp'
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

    // Start initialization
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initTheme);
    } else {
        initTheme();
    }
})();
