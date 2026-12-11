(function (global) {
  "use strict";

  const line = document.querySelector('[data-role="footer-lyrics"]');
  const footer = line?.parentElement;

  function syncHeight() {
    const height = line.hidden ? 0 : footer.getBoundingClientRect().height;
    document.body.style.setProperty("--lyrics-footer-height", height + "px");
  }

  function currentLyric(lyrics, position) {
    if (!Array.isArray(lyrics) || !lyrics.length) return "";
    const seconds = Math.max(0, Number(position) || 0);
    let current = "";
    for (const row of lyrics) {
      if (Number(row.time) > seconds) break;
      current = String(row.text || "").trim();
    }
    return current;
  }

  function render(state) {
    if (!line) return;
    const outputStarted = !state?.output_phase || state.output_phase === "playing";
    const lyric = state?.available !== false && state?.board_connected && state.playing && outputStarted
      ? currentLyric(state.lyrics, state.play_position) : "";
    const visibilityChanged = line.hidden !== !lyric;
    if (line.textContent !== lyric) line.textContent = lyric;
    line.hidden = !lyric;
    footer.toggleAttribute("data-lyrics-active", Boolean(lyric));
    if (footer.dataset.role === "lyrics-footer") footer.hidden = !lyric;
    if (visibilityChanged) syncHeight();
  }

  global.FlitFancyFooterLyrics = { currentLyric, render };
  if (!line) return;

  if (global.ResizeObserver) {
    new global.ResizeObserver(syncHeight).observe(footer);
  }

  // Presence and Tianxin already fetch the audio and dialogue status.
  if (document.querySelector('[data-role="audio-panel"]') || document.querySelector('[data-role="tianxin"]')) {
    global.addEventListener("pagehide", () => render(null));
    return;
  }
  const admin = global.FlitFancyAdmin;
  if (!admin?.isAdminHost() || !global.FlitFancyRefresh) return;

  const scheduler = global.FlitFancyRefresh.create({ concurrency: 1 });
  let playing = false;
  let leaving = false;

  function visibleAndOnline() {
    return !leaving && !document.hidden && global.navigator.onLine !== false;
  }

  scheduler.register({
    id: "footer-lyrics", label: "页脚歌词", requiresAuth: true,
    interval: () => playing ? 600 : 3500,
    async run() {
      const token = admin.token();
      if (!token || !visibleAndOnline()) return { skipped: true };
      try {
        const state = await admin.request("/api/audio/status");
        if (token !== admin.token() || !visibleAndOnline()) return { skipped: true };
        playing = Boolean(state?.available && state.playing);
        render(state);
        return { ok: true };
      } catch (error) {
        if (token === admin.token() && visibleAndOnline()) {
          playing = false;
          render(null);
        }
        return { ok: false, status: error.status };
      }
    },
  });

  function sync() {
    const authenticated = Boolean(admin.token());
    if (!authenticated || !visibleAndOnline()) {
      playing = false;
      render(null);
    }
    scheduler.reconcile({ authenticated, hidden: leaving || document.hidden,
      online: global.navigator.onLine !== false, runNow: true });
  }

  document.addEventListener("visibilitychange", sync);
  global.addEventListener("flitfancy:admin-session-changed", () => {
    playing = false;
    render(null);
    sync();
  });
  global.addEventListener("online", sync);
  global.addEventListener("offline", sync);
  global.addEventListener("pagehide", () => { leaving = true; sync(); });
  global.addEventListener("pageshow", (event) => {
    if (event.persisted) { leaving = false; sync(); }
  });
  sync();
  scheduler.start();
})(window);
