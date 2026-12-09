/* Obsidian theme behaviour, as window.fullfinity islands.
 *
 *   ObsidianReveal        fades frames up as they enter the viewport. Mounted once per page, and
 *                         only does anything when the page allows motion (`js-animate`); otherwise
 *                         every frame is shown at once.
 *   ObsidianHeaderScroll  gives the transparent header its ground once the page has scrolled.
 *   ObsidianCompare       turns a before/after pair into one frame with a dragged dividing line.
 *                         The range input it reveals is the control, so the arrow keys move it;
 *                         without the script the two pictures stay side by side.
 *
 * The ticker bands, the index reveals and the outlined word are CSS alone, and all of them stand
 * still for a visitor who asks for reduced motion.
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

        registry.component('ObsidianReveal', function ObsidianReveal() {
            useEffect(function () {
                var targets = document.querySelectorAll('[data-ob-reveal]');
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
                }, { threshold: 0.08, rootMargin: '0px 0px -6% 0px' });
                targets.forEach(function (el) { observer.observe(el); });
                return function () { observer.disconnect(); };
            }, []);
            return null;
        });

        registry.component('ObsidianHeaderScroll', function ObsidianHeaderScroll(props) {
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

        registry.component('ObsidianCompare', function ObsidianCompare(props) {
            useEffect(function () {
                var frame = document.getElementById(props.id);
                if (!frame) return undefined;
                var range = frame.querySelector('.ob-compare-range');
                if (!range) return undefined;
                function sync() { frame.style.setProperty('--ob-pos', range.value + '%'); }
                range.hidden = false;
                frame.classList.add('is-slider');
                sync();
                range.addEventListener('input', sync);
                return function () {
                    range.removeEventListener('input', sync);
                    frame.classList.remove('is-slider');
                    range.hidden = true;
                };
            }, [props.id]);
            return null;
        });

        if (!document.querySelector('[data-component="ObsidianReveal"]')) {
            var mount = document.createElement('div');
            mount.setAttribute('data-component', 'ObsidianReveal');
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
