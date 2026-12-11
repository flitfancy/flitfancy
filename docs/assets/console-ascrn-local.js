(function () {
  "use strict";

  const panel = document.querySelector('[data-role="ascrn-workbench"]');
  const admin = window.FlitFancyAdmin;
  if (!panel || !admin?.isAdminHost()) return;

  const toggle = panel.querySelector('[data-role="ascrn-online"]');
  const status = panel.querySelector('[data-role="ascrn-online-status"]');
  const form = panel.querySelector('[data-role="ascrn-release-form"]');
  const select = form.querySelector("select");
  const publish = form.querySelector("button");
  const releaseStatus = form.querySelector('[data-role="ascrn-release-status"]');
  const endpoint = "/api/workbench/ascrn";
  let checked = false;
  let onlineRevision = 0;
  let releaseRevision = 0;
  let publishTimer;

  function showStatus(text) {
    status.textContent = text;
    status.hidden = !text;
  }

  function post(data) {
    return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
  }

  async function requestOnline(options) {
    const revision = ++onlineRevision;
    toggle.disabled = true;
    if (!admin.token()) {
      toggle.checked = false;
      showStatus("登录后可设置。");
      return;
    }
    showStatus("");
    try {
      const result = await admin.request(endpoint, options);
      if (revision !== onlineRevision) return;
      checked = result.online;
      toggle.checked = checked;
      toggle.disabled = false;
    } catch (error) {
      if (revision !== onlineRevision) return;
      toggle.checked = checked;
      toggle.disabled = admin.isUnauthorized(error) || !options;
      showStatus(admin.isUnauthorized(error) ? "登录后可设置。" : error.message);
    }
  }

  async function requestReleases(options) {
    const revision = ++releaseRevision;
    clearTimeout(publishTimer);
    form.hidden = !admin.token();
    select.disabled = publish.disabled = true;
    if (form.hidden) return;
    if (options) releaseStatus.textContent = "正在开始发布…";
    try {
      const result = await admin.request(`${endpoint}/releases`, options);
      if (revision !== releaseRevision) return;
      const versions = result.candidates || [];
      const selection = select.value;
      select.replaceChildren(...versions.map(name => new Option(name, name)));
      if (versions.includes(selection)) select.value = selection;
      select.disabled = publish.disabled = !result.ready || !versions.length || !!result.publish?.running;
      const version = result.release ? `当前已发布 v${result.release.versionName}` : "等待首次发布";
      const progress = result.publish?.running ? `正在校验并发布 ${result.publish.filename}` : result.publish?.error;
      releaseStatus.textContent = [version, progress || (!result.ready ? "本机下载地址待配置" : "")].filter(Boolean).join(" · ");
      if (result.publish?.running) publishTimer = setTimeout(() => requestReleases(), 2000);
    } catch (error) {
      if (revision !== releaseRevision) return;
      if (!options && error.status === 404) {
        form.hidden = true;
        return;
      }
      releaseStatus.textContent = error.message;
      if (options && !admin.isUnauthorized(error)) select.disabled = publish.disabled = false;
    }
  }

  function refresh() {
    requestOnline();
    requestReleases();
  }

  toggle.addEventListener("change", () => requestOnline(post({online: toggle.checked})));
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (select.value) requestReleases(post({filename: select.value}));
  });
  window.addEventListener("flitfancy:admin-session-changed", refresh);
  panel.hidden = false;
  refresh();
})();
