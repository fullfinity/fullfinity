/* Crisp theme behaviour, as window.fullfinity islands.
 *
 *   CrispReveal        fades sections in as they enter the viewport. Mounted once per page.
 *   CrispTabs          the feature tabs: click to switch, and arrow keys, Home and End move between
 *                      tabs as the ARIA tabs pattern asks. The panels are shown by CSS from
 *                      aria-selected, so this only moves the selection and the focus.
 *   CrispHeaderScroll  gives the transparent header its ground once the page has scrolled.
 *
 * The beam, the shine and the pulse are CSS, and stop under prefers-reduced-motion.
 */
(function () {
    'use strict';

    function init() {
        if (!window.fullfinity) {
            setTimeout(init, 50);
            return;
        }
        var ff = window.fullfinity;
        var registry = ff.registry;
        var useEffect = ff.useEffect;

        registry.component('CrispReveal', function CrispReveal() {
            useEffect(function () {
                var targets = document.querySelectorAll('[data-cr-reveal]');
                if (!document.documentElement.classList.contains('js-animate') || !('IntersectionObserver' in window)) {
                    targets.forEach(function (el) { el.classList.add('is-in'); });
                    return undefined;
                }
                var observer = new IntersectionObserver(function (entries) {
                    entries.forEach(function (entry) {
                        if (!entry.isIntersecting) return;
                        entry.target.classList.add('is-in');
                        observer.unobserve(entry.target);
                    });
                }, { threshold: 0.1, rootMargin: '0px 0px -5% 0px' });
                targets.forEach(function (el) { observer.observe(el); });
                return function () { observer.disconnect(); };
            }, []);
            return null;
        });

        registry.component('CrispTabs', function CrispTabs(props) {
            useEffect(function () {
                var root = document.getElementById(props.id);
                if (!root) return undefined;
                var tabs = Array.prototype.slice.call(root.querySelectorAll('[role="tab"]'));
                function select(tab, focus) {
                    tabs.forEach(function (other) {
                        var on = other === tab;
                        other.setAttribute('aria-selected', on ? 'true' : 'false');
                        other.tabIndex = on ? 0 : -1;
                    });
                    if (focus) tab.focus();
                }
                function onClick(event) { select(event.currentTarget, false); }
                function onKey(event) {
                    var i = tabs.indexOf(event.currentTarget);
                    var next = null;
                    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = tabs[(i + 1) % tabs.length];
                    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = tabs[(i - 1 + tabs.length) % tabs.length];
                    else if (event.key === 'Home') next = tabs[0];
                    else if (event.key === 'End') next = tabs[tabs.length - 1];
                    if (!next) return;
                    event.preventDefault();
                    select(next, true);
                }
                tabs.forEach(function (tab) {
                    tab.addEventListener('click', onClick);
                    tab.addEventListener('keydown', onKey);
                });
                root.classList.add('is-ready');
                return function () {
                    tabs.forEach(function (tab) {
                        tab.removeEventListener('click', onClick);
                        tab.removeEventListener('keydown', onKey);
                    });
                };
            }, [props.id]);
            return null;
        });

        registry.component('CrispHeaderScroll', function CrispHeaderScroll(props) {
            useEffect(function () {
                var bar = document.getElementById(props.id);
                if (!bar) return undefined;
                var threshold = Number(props.threshold) || 24;
                function sync() { bar.classList.toggle('is-scrolled', window.scrollY > threshold); }
                sync();
                window.addEventListener('scroll', sync, { passive: true });
                return function () { window.removeEventListener('scroll', sync); };
            }, [props.id, props.threshold]);
            return null;
        });

        if (!document.querySelector('[data-component="CrispReveal"]')) {
            var mount = document.createElement('div');
            mount.setAttribute('data-component', 'CrispReveal');
            mount.hidden = true;
            document.body.appendChild(mount);
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
