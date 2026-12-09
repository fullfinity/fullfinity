/* Boxy theme behaviour, as window.fullfinity islands. The only motion in this theme is a button
 * pressing into its shadow, which is CSS; these two islands only wire behaviour.
 *
 *   BoxyHeaderScroll  gives the transparent header its ground once the page has scrolled.
 *   BoxyCompare       turns a before-and-after pair, written as two stacked pictures, into a slider:
 *                     the pictures are laid on top of each other and the range input (native, so
 *                     arrow keys, Page Up/Down, Home and End all move it) sets the dividing line.
 *                     Pointer drags anywhere on the picture move it too. Without script the two
 *                     pictures simply stay stacked, each with its label.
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

        registry.component('BoxyHeaderScroll', function BoxyHeaderScroll(props) {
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

        registry.component('BoxyCompare', function BoxyCompare(props) {
            useEffect(function () {
                var root = document.getElementById(props.id);
                if (!root) return undefined;
                var range = root.querySelector('.bx-ba-range');
                if (!range) return undefined;

                function set(value) {
                    var v = Math.max(0, Math.min(100, Number(value)));
                    root.style.setProperty('--bx-pos', v + '%');
                    range.value = String(v);
                    range.setAttribute('aria-valuetext', Math.round(v) + '%');
                }
                // Measured from the inline start: the left edge, or the right edge on a
                // right-to-left page (where the native range runs right to left too).
                function fromPointer(event) {
                    var box = root.getBoundingClientRect();
                    if (!box.width) return;
                    var rtl = getComputedStyle(root).direction === 'rtl';
                    var offset = rtl ? box.right - event.clientX : event.clientX - box.left;
                    set((offset / box.width) * 100);
                }
                var dragging = false;
                function down(event) {
                    dragging = true;
                    fromPointer(event);
                    if (root.setPointerCapture) root.setPointerCapture(event.pointerId);
                    range.focus({ preventScroll: true });
                }
                function move(event) { if (dragging) fromPointer(event); }
                function up() { dragging = false; }
                function input() { set(range.value); }

                range.hidden = false;
                root.classList.add('is-live');
                set(range.value || 50);
                range.addEventListener('input', input);
                root.addEventListener('pointerdown', down);
                root.addEventListener('pointermove', move);
                root.addEventListener('pointerup', up);
                root.addEventListener('pointercancel', up);
                return function () {
                    range.removeEventListener('input', input);
                    root.removeEventListener('pointerdown', down);
                    root.removeEventListener('pointermove', move);
                    root.removeEventListener('pointerup', up);
                    root.removeEventListener('pointercancel', up);
                    root.classList.remove('is-live');
                    range.hidden = true;
                };
            }, [props.id]);
            return null;
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
