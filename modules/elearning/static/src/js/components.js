// LessonVideoPlayer — the public lesson video island (YouTube / Vimeo, embed-only).
//
// Auto-discovered by the framework (every module's static/src/js/components.js is
// loaded on public/portal pages) and hydrated wherever the lesson template emits
// <div data-component="LessonVideoPlayer" data-props='{...}'>.
//
// It embeds the provider's player, resumes from the learner's last position, and
// reports watch-progress to the server on an interval + on end. The server marks
// the lesson complete once ~95% is watched — the client is never the authority.

const { registry, useRef, useState, useEffect, html, t } = window.fullfinity;

const STYLES = `
.elvp { position: relative; }
.elvp-frame { position: relative; padding-bottom: 56.25%; height: 0; overflow: hidden;
  border-radius: var(--theme-border_radius, 10px); background: #000; }
.elvp-frame > iframe, .elvp-frame > div { position: absolute; top: 0; left: 0; width: 100%; height: 100%; border: 0; }
.elvp-done { margin-top: 10px; font-size: 14px; color: #2f9e44; font-weight: 600; }
`;

// Load an external SDK once; resolve when window[globalKey] is ready.
const _sdkPromises = {};
function loadSdk(src, globalKey, readyHook) {
  if (window[globalKey]) return Promise.resolve(window[globalKey]);
  if (_sdkPromises[globalKey]) return _sdkPromises[globalKey];
  _sdkPromises[globalKey] = new Promise((resolve) => {
    if (readyHook) readyHook(resolve);
    const tag = document.createElement("script");
    tag.src = src;
    tag.async = true;
    document.head.appendChild(tag);
    if (!readyHook) {
      tag.onload = () => resolve(window[globalKey]);
    }
  });
  return _sdkPromises[globalKey];
}

function providerOf(embedUrl) {
  if (!embedUrl) return null;
  if (embedUrl.indexOf("player.vimeo.com") !== -1) return "Vimeo";
  return "YouTube";
}

registry.component("LessonVideoPlayer", function (props) {
  const { embed_url, resume_seconds = 0, progress_url, can_track = false, lesson_id } = props;
  const hostRef = useRef(null);
  const [done, setDone] = useState(false);
  const lastSent = useRef(0);

  useEffect(() => {
    if (!embed_url || !hostRef.current) return;
    let cancelled = false;
    let cleanup = null;

    // Throttled progress report (at most once / 12s), plus immediate on completion.
    const report = (seconds, pct, force) => {
      if (!can_track || !progress_url) return;
      const now = Date.now();
      if (!force && now - lastSent.current < 12000) return;
      lastSent.current = now;
      fetch(progress_url, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ seconds: Math.floor(seconds || 0), pct: pct || 0 }),
      })
        .then((r) => r.ok ? r.json() : null)
        .then((data) => { if (data && data.completed && !cancelled) setDone(true); })
        .catch(() => {});
    };

    const provider = providerOf(embed_url);

    if (provider === "Vimeo") {
      loadSdk("https://player.vimeo.com/api/player.js", "Vimeo").then((Vimeo) => {
        if (cancelled || !Vimeo) return;
        const iframe = document.createElement("iframe");
        iframe.src = embed_url;
        iframe.allow = "autoplay; fullscreen; picture-in-picture";
        iframe.allowFullscreen = true;
        hostRef.current.appendChild(iframe);
        const player = new Vimeo.Player(iframe);
        if (resume_seconds > 0) player.setCurrentTime(resume_seconds).catch(() => {});
        player.on("timeupdate", (d) => report(d.seconds, (d.percent || 0) * 100, false));
        player.on("ended", (d) => report(d.duration, 100, true));
        cleanup = () => { try { player.unload(); } catch (e) {} };
      });
    } else {
      // YouTube IFrame API. The global callback fires once the API is ready.
      const videoId = embed_url.split("/embed/")[1]?.split("?")[0];
      loadSdk("https://www.youtube.com/iframe_api", "YT", (resolve) => {
        const prev = window.onYouTubeIframeAPIReady;
        window.onYouTubeIframeAPIReady = () => { if (prev) prev(); resolve(window.YT); };
        if (window.YT && window.YT.Player) resolve(window.YT);
      }).then((YT) => {
        if (cancelled || !YT || !videoId) return;
        const mount = document.createElement("div");
        hostRef.current.appendChild(mount);
        let poll = null;
        const player = new YT.Player(mount, {
          videoId,
          playerVars: { rel: 0, modestbranding: 1, start: Math.floor(resume_seconds || 0) },
          events: {
            onStateChange: (e) => {
              if (e.data === YT.PlayerState.PLAYING) {
                if (poll) clearInterval(poll);
                poll = setInterval(() => {
                  const seconds = player.getCurrentTime ? player.getCurrentTime() : 0;
                  const d = player.getDuration ? player.getDuration() : 0;
                  report(seconds, d ? (seconds / d) * 100 : 0, false);
                }, 5000);
              } else if (e.data === YT.PlayerState.ENDED) {
                if (poll) clearInterval(poll);
                report(player.getDuration(), 100, true);
              } else if (poll) {
                clearInterval(poll);
              }
            },
          },
        });
        cleanup = () => { if (poll) clearInterval(poll); try { player.destroy(); } catch (e) {} };
      });
    }

    return () => { cancelled = true; if (cleanup) cleanup(); };
  }, [embed_url, lesson_id]);

  return html`
    <div class="elvp">
      <style>${STYLES}</style>
      <div class="elvp-frame" ref=${hostRef}></div>
      ${done ? html`<div class="elvp-done">${t('✓ Lesson completed')}</div>` : null}
    </div>
  `;
});
