(function (global) {
  "use strict";

  function create({ query, request, refresh, isAdmin }) {
    const panel = query(".presence-music");
    if (!panel) return null;
    const get = (name) => panel.querySelector('[data-music="' + name + '"]');
    const choose = get("choose");
    const chooseHome = choose.parentElement;
    const boardPause = query('[data-role="audio-play-pause"]');
    const play = get("play");
    const previous = get("previous");
    const next = get("next");
    const form = panel.querySelector("form");
    const directory = get("directory");
    const save = get("save");
    const modes = panel.querySelectorAll("[data-music-mode]");
    const message = get("message");
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(global.location.hostname);
    let state = null;
    let pending = false;
    let revision = 0;
    let feedback = "";
    let unavailable = "";

    function paint() {
      const music = state?.music;
      const active = Boolean(music?.active);
      const blocked = !music || pending || Boolean(state?.ota?.busy);
      const switching = Boolean(music?.switching);
      if (state?.playing && boardPause) {
        if (choose.parentElement !== boardPause.parentElement) boardPause.before(choose);
      } else if (choose.parentElement !== chooseHome) {
        chooseHome.prepend(choose);
      }
      choose.disabled = blocked || active || !local;
      choose.title = local ? "" : "请在音频服务电脑上的本机存在页指定文件夹";
      play.disabled = blocked || !state?.board_connected || switching ||
        (active ? !state.metadata : Boolean(state?.playing));
      play.textContent = active ? (state.play_paused ? "继续" : "暂停") : "播放";
      previous.disabled = blocked || switching || !music?.ready || !music?.previous;
      next.disabled = blocked || switching || !music?.ready;
      save.disabled = choose.disabled;
      for (const button of modes) {
        button.disabled = blocked;
        button.setAttribute("aria-pressed", String(button.dataset.musicMode === music?.mode));
      }
      const detail = feedback || music?.error || unavailable || (music && !state.board_connected ? "等待板子连接" : "");
      if (message.textContent !== detail) message.textContent = detail;
    }

    function toggleForm(open) {
      form.hidden = !open;
      choose.setAttribute("aria-expanded", String(open));
      if (open) {
        directory.value = state?.music?.directory || "";
        directory.focus();
        directory.select();
      }
    }

    function render(snapshot) {
      state = snapshot;
      unavailable = snapshot.music ? "" : "音频服务更新并启动后可使用歌单";
      paint();
    }

    function clear(reason) {
      revision++;
      state = null;
      pending = false;
      feedback = "";
      unavailable = reason || "本机音频服务未连接";
      toggleForm(false);
      directory.value = "";
      paint();
    }

    async function send(action, value, path = "/api/audio/music") {
      if (!state?.music || !isAdmin() || pending) return;
      const current = revision;
      feedback = "";
      pending = true;
      paint();
      try {
        const result = await request(path, { method: "POST", body: JSON.stringify({ action, value }) });
        if (current !== revision || !isAdmin()) return;
        if (path === "/api/audio/music") state = { ...state, music: result };
        if (action === "folder") {
          toggleForm(false);
          choose.focus();
        }
        await refresh();
      } catch (error) {
        if (current === revision && isAdmin()) feedback = error.message;
        if (error.status === 401) await refresh();
      } finally {
        if (current === revision) {
          pending = false;
          paint();
        }
      }
    }

    choose.addEventListener("click", () => toggleForm(form.hidden));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!save.disabled) void send("folder", directory.value);
    });
    play.addEventListener("click", () => {
      if (state?.music?.active) {
        void send(state.play_paused ? "play-resume" : "play-pause", undefined, "/api/audio/control");
      } else {
        void send("play");
      }
    });
    for (const button of modes) {
      button.addEventListener("click", () => void send("mode", button.dataset.musicMode));
    }
    previous.addEventListener("click", () => void send("previous"));
    next.addEventListener("click", () => void send("next"));
    return { render, clear };
  }

  global.FlitFancyPresenceMusic = { create };
})(window);
