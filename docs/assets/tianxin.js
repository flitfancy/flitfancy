/* 天心使用已保存的回合记录。对话由原有 AstrBot 入口发送。 */
(function (global) {
  "use strict";

  const phaseLabels = {
    "input.user": "接收用户输入",
    "semantic.requested": "请求语义提取",
    "semantic.responded": "收到提取结果",
    "semantic.result": "校验状态更新",
    "decision.created": "生成状态和行为决定",
    "turn.requested": "记录本轮模型请求",
    "model.completed": "收到模型回复",
    "output.dispatched": "记录出口回执",
  };
  const resultLabels = {
    applied: "已更新", no_events: "本次无状态变更", pending: "待处理",
    rejected: "未通过校验", stale: "结果已过期", error: "提取失败",
    superseded: "已有成功结果", conflict: "记录冲突",
  };
  const roleLabels = {user: "你", assistant: "小流萤", system: "系统", tool: "工具"};
  const focusLabels = {active: "进行中", paused: "已暂停", completed: "已完成"};
  const stateFields = [["comfort", "舒适度"], ["mood", "情绪倾向"], ["activation", "活跃度"]];
  const formatter = new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    hourCycle: "h23", timeZone: "Asia/Shanghai",
  });
  const clock = new Intl.DateTimeFormat("zh-CN", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23", timeZone: "Asia/Shanghai",
  });

  function formatTime(value) {
    const date = new Date(value);
    return Number.isFinite(date.valueOf()) ? formatter.format(date) : "时间未记录";
  }

  function stateText(state) {
    const lines = stateFields.filter(([key]) => Number.isFinite(state[key]))
      .map(([key, label]) => `${label}  ${state[key].toFixed(2)}`);
    if (state.focus) lines.push(`关注  ${state.focus} ${focusLabels[state.focus_status] || ""}`.trimEnd());
    return lines.join("\n");
  }

  function contextText(context) {
    const sections = [];
    if (context.message) sections.push("本轮消息\n" + context.message);
    if (context.extra) sections.push("随本轮附带的文字\n" + context.extra);
    if (context.history.length) {
      sections.push(`对话上下文（显示 ${context.history.length} 条，共 ${context.history_count} 条）\n` +
        context.history.map(function (message) {
          return `${roleLabels[message.role] || "消息"}\n${message.text || "此条没有文字内容"}`;
        }).join("\n\n"));
    }
    return sections.join("\n\n");
  }

  function traceText(trace) {
    return trace.map(function (event) {
      const note = event.kind === "semantic.result" ? (resultLabels[event.note] || event.note) : event.note;
      return `${formatTime(event.at)}  ${phaseLabels[event.kind] || "回合事件"}` + (note ? "\n" + note : "");
    }).join("\n\n");
  }

  function panels(turn) {
    const state = stateText(turn.state);
    const context = contextText(turn.context);
    const decision = turn.trace.find((entry) => entry.kind === "decision.created");
    return {
      state: {summary: turn.state.focus || state.split("\n")[0] || "这轮没有状态快照",
        detail: state || "这轮没有可查看的状态快照。", at: decision?.at},
      prompt: {summary: turn.prompt ? "已记录系统提示词" : "这轮没有提示词",
        detail: turn.prompt || "这轮没有可查看的系统提示词。", at: turn.prompt ? turn.at : null},
      context: {summary: `${turn.context.history_count} 条历史消息`,
        detail: context || "这轮没有可查看的文字上下文。", at: context ? turn.at : null},
      knowledge: {summary: "暂无检索记录", detail: "这轮暂无知识库来源记录。"},
      trace: {summary: `${turn.trace.length} 项处理记录`, detail: traceText(turn.trace), at: turn.trace.at(-1)?.at},
    };
  }

  function create({root, request, readWords, adminHost, openLogin}) {
    const el = (name) => root.querySelector(`[data-tianxin="${name}"]`);
    const controls = el("controls");
    const round = el("round");
    const refreshButton = el("refresh");
    const detail = el("detail");
    const detailTitle = el("detail-title");
    const detailContent = el("detail-content");
    const status = el("status");
    const model = el("model");
    const login = el("login");
    const cards = Array.from(root.querySelectorAll("[data-tianxin-panel]")).map(function (button) {
      const summary = button.querySelector("[data-tianxin-preview]");
      return {key: button.dataset.tianxinPanel, button, summary,
        time: button.querySelector("[data-tianxin-time]"), initial: summary.textContent};
    });
    const wordsCard = cards.find((card) => card.key === "words");
    let authenticated = null;
    let revision = 0;
    let busy = false;
    let selected = "";
    let content = null;
    let words = null;
    let pendingWords = null;
    let latestSeq = null;
    let openPanel = null;

    function renderCard(card, panel) {
      const date = panel?.at ? new Date(panel.at) : null;
      const hasTime = date !== null && Number.isFinite(date.valueOf());
      card.button.disabled = card.key === "words" ? !authenticated : !panel;
      card.summary.textContent = panel?.summary || card.initial;
      card.time.textContent = hasTime ? clock.format(date) : "—";
      card.time.title = hasTime ? formatTime(date) : "暂无更新时间";
    }

    async function refreshWords() {
      if (!authenticated || pendingWords) return;
      const epoch = revision;
      pendingWords = Promise.resolve().then(readWords);
      try {
        const snapshot = await pendingWords;
        if (revision !== epoch || !snapshot) return;
        words = {summary: "当前转置", detail: snapshot.text, at: snapshot.at};
        renderCard(wordsCard, words);
        if (openPanel === "words" && detail.open) detailContent.textContent = words.detail;
      } catch {
        if (revision !== epoch) return;
        if (!words) {
          words = {summary: "转置暂不可用", detail: "暂时无法读取转置。"};
          renderCard(wordsCard, words);
          if (openPanel === "words" && detail.open) detailContent.textContent = words.detail;
        }
      } finally {
        if (revision === epoch) pendingWords = null;
      }
    }

    function render(turn) {
      content = turn ? panels(turn) : null;
      model.textContent = turn?.model || "";
      model.hidden = !model.textContent;
      for (const card of cards) {
        renderCard(card, card.key === "words" ? words : content?.[card.key]);
      }
    }

    function renderRounds(recent, turn) {
      const choices = [new Option("最新记录", "")];
      for (const row of recent) choices.push(new Option(formatTime(row.at), String(row.seq)));
      if (selected && turn && !recent.some((row) => String(row.seq) === selected)) {
        choices.push(new Option(formatTime(turn.at), String(turn.seq)));
      }
      round.replaceChildren(...choices);
      round.value = selected;
    }

    function setAuthenticated(value) {
      if (authenticated === value) return;
      authenticated = value;
      revision++;
      busy = false;
      selected = "";
      words = pendingWords = latestSeq = openPanel = null;
      controls.hidden = !value;
      el("chat").hidden = !value;
      login.hidden = value || !adminHost;
      el("private-link").hidden = adminHost;
      if (detail.open) detail.close();
      detailTitle.textContent = "";
      detailContent.textContent = "";
      render(null);
      renderRounds([], null);
      round.disabled = refreshButton.disabled = false;
      status.textContent = value ? "正在读取回合记录…" : "登录后可查看她的回合记录";
      if (value) void refreshWords();
    }

    async function refresh(next = selected) {
      if (!authenticated || busy || detail.open) return {skipped: true};
      const epoch = revision;
      busy = true;
      round.disabled = refreshButton.disabled = true;
      try {
        const suffix = next ? "?seq=" + encodeURIComponent(next) : "";
        const response = await request("/api/tianxin/turn" + suffix, {cache: "no-store"});
        if (revision !== epoch) return {skipped: true};
        const newestSeq = response.recent[0]?.seq ?? null;
        if (newestSeq !== null && latestSeq !== null && newestSeq !== latestSeq) void refreshWords();
        latestSeq = newestSeq;
        selected = response.turn ? next : "";
        render(response.turn);
        renderRounds(response.recent, response.turn);
        status.textContent = response.turn ? "记录于 " + formatTime(response.turn.at)
          : !response.available ? "天心记录源暂未接通"
          : next ? "该回合已不可用，可刷新查看最新记录" : "还没有保存的回合";
        return {ok: true};
      } catch (error) {
        if (revision !== epoch) return {skipped: true};
        round.value = selected;
        status.textContent = content ? "刷新失败，显示上次读取的回合" : "暂时无法读取天心记录";
        return {ok: false, status: error.status};
      } finally {
        if (revision === epoch) {
          busy = false;
          round.disabled = refreshButton.disabled = false;
        }
      }
    }

    login.addEventListener("click", openLogin);
    refreshButton.addEventListener("click", function () {
      void refresh();
      void refreshWords();
    });
    round.addEventListener("change", () => void refresh(round.value));
    for (const card of cards) {
      card.button.addEventListener("click", function () {
        const panel = card.key === "words" ? words : content?.[card.key];
        if (!authenticated || (card.key !== "words" && !panel)) return;
        openPanel = card.key;
        detailTitle.textContent = card.button.querySelector("strong").textContent;
        detailContent.textContent = panel?.detail || "正在读取转置…";
        detail.showModal();
        if (card.key === "words") void refreshWords();
      });
    }
    detail.addEventListener("close", function () {
      if (detail.open) return;
      openPanel = null;
      detailTitle.textContent = "";
      detailContent.textContent = "";
    });

    return {setAuthenticated, refresh};
  }

  global.FlitFancyTianxin = {create};
})(window);
