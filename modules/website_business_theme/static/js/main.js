/* Business theme behaviour, as window.fullfinity islands. Calm by design: fades only.
 *
 *   BusinessReveal        fades sections in as they enter the viewport. Mounted once per page;
 *                         under reduced motion the CSS shows everything at once.
 *   BusinessHeaderScroll  gives the transparent header its ground once the page has scrolled.
 *   BusinessCompare       turns each before/after pair into one frame with a slider (a range
 *                         input, so the arrow keys move it). Without it the pair stays side by side.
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

        registry.component('BusinessReveal', function BusinessReveal() {
            useEffect(function () {
                var targets = document.querySelectorAll('[data-bz-reveal]');
                var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                if (calm || !document.documentElement.classList.contains('js-animate') || !('IntersectionObserver' in window)) {
                    targets.forEach(function (el) { el.classList.add('is-in'); });
                    return undefined;
                }
                var observer = new IntersectionObserver(function (entries) {
                    entries.forEach(function (entry) {
                        if (!entry.isIntersecting) return;
                        entry.target.classList.add('is-in');
                        observer.unobserve(entry.target);
                    });
                }, { threshold: 0.08, rootMargin: '0px 0px -5% 0px' });
                targets.forEach(function (el) { observer.observe(el); });
                return function () { observer.disconnect(); };
            }, []);
            return null;
        });

        registry.component('BusinessHeaderScroll', function BusinessHeaderScroll(props) {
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

        registry.component('BusinessCompare', function BusinessCompare() {
            useEffect(function () {
                var figures = document.querySelectorAll('[data-bz-compare]:not(.is-slider)');
                figures.forEach(function (fig) {
                    var pair = fig.querySelector('.bz-ba-pair');
                    if (!pair) return;
                    var range = document.createElement('input');
                    range.type = 'range';
                    range.min = '0';
                    range.max = '100';
                    range.value = '50';
                    range.className = 'bz-ba-range';
                    range.setAttribute('aria-label', fig.getAttribute('data-label') || '');
                    var handle = document.createElement('span');
                    handle.className = 'bz-ba-handle';
                    handle.setAttribute('aria-hidden', 'true');
                    range.addEventListener('input', function () { fig.style.setProperty('--bz-pos', range.value + '%'); });
                    pair.appendChild(range);
                    pair.appendChild(handle);
                    fig.classList.add('is-slider');
                });
                return undefined;
            }, []);
            return null;
        });

        ['BusinessReveal', 'BusinessCompare'].forEach(function (name) {
            if (name === 'BusinessCompare' && !document.querySelector('[data-bz-compare]')) return;
            if (document.querySelector('[data-component="' + name + '"]')) return;
            var el = document.createElement('div');
            el.setAttribute('data-component', name);
            el.hidden = true;
            document.body.appendChild(el);
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
