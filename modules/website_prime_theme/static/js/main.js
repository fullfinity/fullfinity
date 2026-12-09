/* Prime theme behaviour, as window.fullfinity islands. Calm by design: gentle fades only.
 *
 *   PrimeReveal        fades sections in as they enter the viewport. Mounted once per page. It marks
 *                      the page with `pm-motion` before hiding anything, so without script, or under
 *                      reduced motion, everything is simply shown.
 *   PrimeHeaderScroll  gives the transparent header its ground once the page has scrolled.
 *   PrimeBeforeAfter   turns each before/after pair into a keyboard-operable slider (RTL aware).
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

        registry.component('PrimeReveal', function PrimeReveal() {
            useEffect(function () {
                var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                if (calm || !('IntersectionObserver' in window)) return undefined;
                var targets = Array.prototype.filter.call(document.querySelectorAll('[data-pm-reveal]'), function (el) {
                    return el.getBoundingClientRect().top > window.innerHeight;
                });
                if (!targets.length) return undefined;
                document.documentElement.classList.add('pm-motion');
                var observer = new IntersectionObserver(function (entries) {
                    entries.forEach(function (entry) {
                        if (!entry.isIntersecting) return;
                        entry.target.classList.add('is-in');
                        observer.unobserve(entry.target);
                    });
                }, { threshold: 0.08, rootMargin: '0px 0px -5% 0px' });
                // Anything already on screen stays visible; only what is below the fold waits.
                document.querySelectorAll('[data-pm-reveal]').forEach(function (el) {
                    if (targets.indexOf(el) === -1) el.classList.add('is-in');
                });
                targets.forEach(function (el) { observer.observe(el); });
                return function () { observer.disconnect(); };
            }, []);
            return null;
        });

        registry.component('PrimeHeaderScroll', function PrimeHeaderScroll(props) {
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

        // Before/after: turn each side-by-side pair into a slider. The range input is the control (so
        // keyboard and screen readers get a native slider), and its value is the reveal measured from
        // the inline start, which a range input already runs along on a right-to-left page.
        registry.component('PrimeBeforeAfter', function PrimeBeforeAfter() {
            useEffect(function () {
                var cleanups = [];
                document.querySelectorAll('[data-pm-ba]:not(.is-slider)').forEach(function (box) {
                    var range = document.createElement('input');
                    range.type = 'range';
                    range.min = '0';
                    range.max = '100';
                    range.value = '50';
                    range.className = 'pm-ba-range';
                    range.setAttribute('aria-label', box.getAttribute('data-label') || '');
                    var handle = document.createElement('span');
                    handle.className = 'pm-ba-handle';
                    handle.setAttribute('aria-hidden', 'true');
                    function sync() { box.style.setProperty('--pm-pos', range.value + '%'); }
                    range.addEventListener('input', sync);
                    box.appendChild(handle);
                    box.appendChild(range);
                    box.classList.add('is-slider');
                    sync();
                    cleanups.push(function () { range.removeEventListener('input', sync); });
                });
                return function () { cleanups.forEach(function (fn) { fn(); }); };
            }, []);
            return null;
        });

        ['PrimeReveal', 'PrimeBeforeAfter'].forEach(function (name) {
            if (name === 'PrimeBeforeAfter' && !document.querySelector('[data-pm-ba]')) return;
            if (document.querySelector('[data-component="' + name + '"]')) return;
            var mount = document.createElement('div');
            mount.setAttribute('data-component', name);
            mount.hidden = true;
            document.body.appendChild(mount);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
