/* 控制台与存在页共用启动编排；只初始化当前页面拥有的功能模块。 */
(async function () {
  "use strict";

  const PUBLIC_BASE = "https://api.flitfancy.com";
  const SENSOR_REFRESH_MS = 5000;
  const CONFIG_REFRESH_MS = 60000;
  const SENSOR_MODE_KEY = "flitfancy.presence.sensor-source";
  const query = function (selector) { return document.querySelector(selector); };
  const failures = new Set();

  function reportFailure(name) {
    failures.add(name);
    query('[data-role="module-error-text"]').textContent =
      Array.from(failures).join("、") + "暂不可用，可刷新页面重试。";
    query('[data-role="module-error"]').hidden = false;
  }

  query('[data-role="module-reload"]').addEventListener("click", function () {
    window.location.reload();
  });

  // Only retry missing exports; successful scripts and running modules are never reinitialized.
  async function recoverScript(original) {
    const exportName = original.dataset.consoleModule;
    for (let attempt = 1; !window[exportName] && attempt <= 2; attempt++) {
      await new Promise(function (resolve) {
        const script = document.createElement("script");
        let timer;
        function finish() {
          clearTimeout(timer);
          script.onload = script.onerror = null;
          script.remove();
          resolve();
        }
        script.src = original.src + "&console_retry=" + attempt;
        script.onload = script.onerror = finish;
        timer = setTimeout(finish, 3000);
        document.head.appendChild(script);
      });
    }
  }

  await Promise.all(Array.from(document.querySelectorAll("script[data-console-module]")).map(recoverScript));
  if (!window.FlitFancyAdmin) {
    reportFailure("登录组件");
    return; // Never initialize private controls without the authentication core.
  }
  if (!window.FlitFancyRefresh) { reportFailure('刷新调度'); return; }
  const serverOnline = window.FlitFancyAdmin.isAdminHost();
  const tianxinRoot = query('[data-role="tianxin"]');
  const pageName = tianxinRoot ? 'tianxin' : query('[data-role="bridge-panel"]') ? 'console' : 'presence';
  if (pageName === 'presence' && window.location?.hash === '#tianxin') {
    window.location.replace('tianxin.html');
    return;
  }
  const scheduler = window.FlitFancyRefresh.create({concurrency: 3});
  let authenticated = null, authRevision = 0, backendReady = false, statusChecked = false, loginRequired = null;
  let dialogueRevision = "";
  let sensorMode = "public";
  let sensorRevision = 0;
  const sensorSource = query('[data-role="sensor-source"]');
  const sensorSourceToggle = query('[data-role="sensor-source-toggle"]');

  window.FlitFancyAdmin.installErrorHandler('[data-role="js-error"]');

  function createModule(name, factory, options, dependencies) {
    try {
      if (!factory || (dependencies || []).some(function (value) { return !value; })) {
        throw new Error("Module unavailable");
      }
      return { name: name, instance: factory.create(options) };
    } catch (e) {
      reportFailure(name);
      return null;
    }
  }

  // Keep UI failures outside the network/authentication error path.
  function call(module, method, ...args) {
    if (!module || typeof module.instance[method] !== "function") return;
    try {
      const result = module.instance[method](...args);
      if (result && typeof result.catch === "function") {
        return result.catch(function () { reportFailure(module.name); });
      }
      return result;
    } catch (e) {
      reportFailure(module.name);
    }
  }

  function setStatus(ok, message) {
    query('[data-role="status"]').textContent = message || "";
    query('[data-role="dot"]').classList.toggle("offline", !ok);
  }

  async function request(url, options) {
    const epoch = authRevision;
    try { return await window.FlitFancyAdmin.request(url, options); }
    catch (error) {
      if (window.FlitFancyAdmin.isUnauthorized(error) && epoch === authRevision) {
        syncContext();
        if (!call(admin,'token')) {
          updateLoginRequired(true);
          if (serverOnline) setStatus(false,'需要登录');
        }
      }
      throw error;
    }
  }

  function updateLoginRequired(required) {
    if (loginRequired === required) return;
    loginRequired = required;
    call(admin, 'setLoginRequired', required);
  }

  function fetchPublic(url) {
    return window.FlitFancyAdmin.fetchRaw(url, {authMode:'none',cache:'no-store'});
  }

  async function readSensorRows(mode) {
    if (mode === "local") {
      const data = await request("/api/sensors/latest");
      return Array.isArray(data.rows) ? data.rows : [];
    }
    const response = await fetchPublic(PUBLIC_BASE + "/sensors/latest");
    if (!response.ok) throw Object.assign(new Error("public sensor request failed"), {status:response.status});
    const data = await response.json();
    return Array.isArray(data.rows) ? data.rows : [];
  }

  function restoreSensorMode(fallback = "local") {
    try {
      const saved = window.sessionStorage.getItem(SENSOR_MODE_KEY);
      if (saved === "local" || saved === "public") return saved;
    } catch { /* The signed-in default still works without browser storage. */ }
    return fallback;
  }

  function rememberSensorMode(mode) {
    try {
      if (mode) window.sessionStorage.setItem(SENSOR_MODE_KEY,mode);
      else window.sessionStorage.removeItem(SENSOR_MODE_KEY);
    } catch { /* The page still works without browser storage. */ }
  }

  function setSensorMode(mode) {
    if (sensorMode === mode) return;
    sensorMode = mode;
    sensorRevision++;
    call(sensors,"render",[]);
    if (sensorSource) sensorSource.textContent = mode === "local" ? "等待本机实时" : "等待公开快照";
  }

  async function sendRequest(url, body) {
    return request(url, {method:"POST", body:JSON.stringify(body || {})});
  }

  async function readTianxinWords() {
    const epoch = authRevision;
    const sourceEpoch = sensorRevision;
    const authorized = () => epoch === authRevision && sourceEpoch === sensorRevision && serverOnline && !!call(admin,"token");
    if (!authorized()) return null;
    const transpose = window.FlitFancyPresenceTranspose;
    const capturedAt = Date.now();
    const [rows, flitime] = await Promise.all([
      readSensorRows(sensorMode).catch(() => []),
      transpose.readFlitime(request, authorized),
    ]);
    return authorized() ? transpose.compose(transpose.sensingSnapshot(rows, capturedAt), flitime, capturedAt) : null;
  }

  const services = query('[data-role="ffs-start"]') ? createModule("服务状态", window.FlitFancyConsoleServices) : null;
  const sensors = query('[data-role="sensor-grid"]') ? createModule("环境数据", window.FlitFancyConsoleSensors, {
    query:query, request:request, publicBase:PUBLIC_BASE, overviewRefreshMs:CONFIG_REFRESH_MS, scheduler:scheduler,
    readFlitime:function () { return call(flitime,"readSnapshot"); },
  }, [window.FlitFancySensorState, window.FlitFancyConsoleOverview, window.FlitFancyPresenceTranspose]) : null;
  const authOnly = !query('[data-role="admin-panel"]');
  const admin = createModule("管理面板", window.FlitFancyConsoleAdmin, {
    query:query, authOnly:authOnly, pageName:pageName + ".html", isServerOnline:function () { return serverOnline; },
    externalModelSettings:!!(serverOnline && query('[data-role="gpt-admin-settings"]')),
    onAuthenticated:function () { syncContext(true); },
    onSignedOut:function () {
      authenticated = false; authRevision++;
      clearPrivateViews();
      scheduler.reconcile({authenticated:false});
    },
  }, authOnly ? [] : [window.FlitFancyPanelShell, window.FlitFancyVisits]);
  const chat = (serverOnline || !tianxinRoot) && query('[data-role="chat-log"]') ? createModule("对话", serverOnline ? window.FlitFancyConsoleDialogue : window.FlitFancyConsoleChat, {
    query:query, sendRequest:sendRequest, publicBase:PUBLIC_BASE, fetchPublic:fetchPublic,
    title:tianxinRoot ? "与小流萤对话" : undefined,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
    setStatus:function (text) { query('[data-role="chat-status"]').textContent = text || ""; },
  }) : null;
  const tianxin = tianxinRoot ? createModule("天心", window.FlitFancyTianxin, {
    root:tianxinRoot, request:request, adminHost:serverOnline, readWords:readTianxinWords,
    openLogin:function () { call(admin,"enterManagement"); },
  }, [window.FlitFancySensorState, window.FlitFancyPresenceTranspose]) : null;
  const gpt = query('[data-role="gpt-chat-panel"]') ? createModule("模型对话", window.FlitFancyConsoleGPT, {
    query:query, request:request, publicMode:!serverOnline, publicBase:PUBLIC_BASE,
  }) : null;
  const gptSettings = serverOnline && query('[data-role="gpt-admin-settings"]') ? createModule("模型设置", window.FlitFancyGPTSettings, {
    query:query, request:request, publicBase:PUBLIC_BASE,
  }) : null;
  const consultations = serverOnline && query('[data-role="consultation-panel"]') ? createModule("咨询记录", window.FlitFancyConsultations, {
    query:query, request:request,
  }) : null;
  const audio = query('[data-role="audio-panel"]') ? createModule("音频面板", window.FlitFancyConsoleAudio, {
    query:query, request:request, scheduler:scheduler,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
    fetchRaw:function (url) { return window.FlitFancyAdmin.fetchRaw(url); },
    onLoginRequired:function () { updateLoginRequired(true); },
    onState:function (state) { call(chat,"updateState",state); },
  }) : null;
  const sensorOta = query('[data-role="sensor-ota-toggle"]') ? createModule("感知板固件", window.FlitFancySensorOta, {
    query:query, request:request, scheduler:scheduler,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
    onLoginRequired:function () { updateLoginRequired(true); },
  }) : null;
  const flitime = query('[data-flitime="form"]') ? createModule("Flitime", window.FlitFancyConsoleFlitime, {
    query:query, request:request, scheduler:scheduler, ota:window.FlitFancySensorOta,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
    onLoginRequired:function () { syncContext(); updateLoginRequired(true); },
  }, [window.FlitFancySensorOta, window.FlitFancyPresenceTranspose]) : null;
  const launcher = query('[data-role="launcher-panel"]') ? createModule("本机启动", window.FlitFancyConsoleLauncher, {
    query:query, request:request, scheduler:scheduler,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
  }) : null;
  const activity = query('[data-role="activity-panel"]') ? createModule("电脑使用", window.FlitFancyConsoleActivity, {
    query:query, request:request, scheduler:scheduler,
    fetchRaw:function (url) { return window.FlitFancyAdmin.fetchRaw(url); },
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
  }) : null;
  const bridge = query('[data-role="bridge-panel"]') ? createModule("全界之桥", window.FlitFancyConsoleBridge, {
    query:query, request:request, scheduler:scheduler,
    isServerOnline:function () { return serverOnline; },
    isAdmin:function () { return !!call(admin,"token"); },
  }, [window.FlitFancyBridgeHash, window.FlitFancyBridgeFiles]) : null;
  const heartbeats = query('[data-role="heartbeat-panel"]') ? createModule("刷新心跳", window.FlitFancyHeartbeats, {
    query:query, scheduler:scheduler, request:request,
    isAdmin:function () { return !!call(admin,"token"); },
    isServerOnline:function () { return serverOnline; },
  }) : null;

  const collectors = query('[data-role="collector-panel"]') ? createModule("手机采集", window.FlitFancyCollectors, {
    query:query, request:request, scheduler:scheduler,
    isAdmin:function () { return !!call(admin,"token"); },
    isServerOnline:function () { return serverOnline; },
  }) : null;

  function clearPrivateViews() {
    rememberSensorMode(null);
    if (sensorSourceToggle) { sensorSourceToggle.hidden = true; sensorSourceToggle.textContent = "查看本机实时"; }
    setSensorMode("public");
    call(chat,"updateState",null);
    call(gpt,"clearPrivate");
    call(gptSettings,"clearPrivate");
    call(consultations,"clearPrivate");
    call(tianxin,"setAuthenticated",false);
    if (tianxinRoot) {
      dialogueRevision = "";
      window.FlitFancyFooterLyrics?.render(null);
    }
    for (const module of [audio,sensorOta,flitime,activity,bridge,launcher,sensors,heartbeats,collectors]) call(module,"clearPrivate");
  }
  function syncContext(runNow) {
    const signedIn = !!call(admin,"token");
    const online = !window.navigator || window.navigator.onLine !== false;
    if (authenticated !== signedIn) {
      authenticated = signedIn; authRevision++;
      if (!signedIn) clearPrivateViews();
      else if (serverOnline) setSensorMode(restoreSensorMode());
    } else if (runNow && serverOnline && signedIn) setSensorMode(restoreSensorMode(sensorMode));
    if (sensorSourceToggle) {
      sensorSourceToggle.hidden = !(serverOnline && signedIn);
      sensorSourceToggle.disabled = !backendReady;
      sensorSourceToggle.textContent = sensorMode === "local" ? "查看公开快照" : "查看本机实时";
    }
    call(gpt,"setAuthenticated",serverOnline ? signedIn : true);
    call(gptSettings,"setAuthenticated",signedIn);
    call(consultations,"setAuthenticated",signedIn);
    call(tianxin,"setAuthenticated",serverOnline && signedIn);
    call(flitime,"setAuthenticated",signedIn);
    if (!online) { setStatus(false,'网络离线'); call(services,'update',null); }
    scheduler.reconcile({authenticated:signedIn,hidden:!!document.hidden,
      online:online,runNow:runNow === true});
    call(heartbeats,"refresh");
  }

  async function refreshStatus() {
    const epoch = authRevision;
    try {
      const status = await request("/api/status");
      if (epoch !== authRevision) return {skipped:true};
      const wasReady = backendReady;
      backendReady = true; statusChecked = true;
      if (sensorSourceToggle) sensorSourceToggle.disabled = false;
      setStatus(true,call(admin,"token") ? "管理员已连接" : "本机服务已连接");
      updateLoginRequired(!call(admin,"token"));
      call(chat,"setEnabled",status.dialogue_enabled !== false);
      call(services,"setProtocolName",status.protocol_name);
      call(services,"update",status.services);
      if (!wasReady && sensorJob) void sensorJob.refresh();
      return {ok:true};
    } catch (error) {
      if (epoch !== authRevision) return {skipped:true};
      const first = !statusChecked;
      backendReady = false; statusChecked = true;
      if (sensorSourceToggle) sensorSourceToggle.disabled = true;
      const needsLogin = window.FlitFancyAdmin.isUnauthorized(error);
      setStatus(false,needsLogin ? "需要登录" : "服务暂不可用");
      if (needsLogin) updateLoginRequired(true);
      call(services,"update",null);
      if (first && sensorJob) void sensorJob.refresh();
      return {ok:false,status:error.status};
    }
  }
  async function refreshSensors() {
    const epoch = authRevision;
    const mode = sensorMode;
    const sourceEpoch = sensorRevision;
    if (mode === "local" && (!serverOnline || !backendReady || !call(admin,"token"))) return {skipped:true};
    const isCurrent = () => epoch === authRevision && sourceEpoch === sensorRevision;
    try {
      const rows = await readSensorRows(mode);
      if (!isCurrent()) return {skipped:true};
      rows.forEach(function (row) { call(sensors,"notePressure",row); });
      call(sensors,"render",rows);
      if (sensorSource) sensorSource.textContent = mode === "local" ? "本机实时" : "公开快照";
      return {ok:true};
    } catch (error) { return isCurrent() ? {ok:false,status:error.status} : {skipped:true}; }
  }

  async function refreshTianxinDialogue() {
    const epoch = authRevision;
    try {
      const state = await request("/api/audio/status", {cache:"no-store"});
      if (epoch !== authRevision) return {skipped:true};
      call(chat,"updateState",state);
      window.FlitFancyFooterLyrics?.render(state);
      const revision = state?.conversation?.revision;
      if (revision && revision !== dialogueRevision) {
        const conversationChanged = Boolean(dialogueRevision);
        dialogueRevision = revision;
        if (conversationChanged && tianxinJob) void tianxinJob.refresh({rerun:true});
      }
      return {ok:true};
    } catch (error) {
      if (epoch !== authRevision) return {skipped:true};
      call(chat,"updateState",null);
      window.FlitFancyFooterLyrics?.render(null);
      return {ok:false,status:error.status};
    }
  }

  scheduler.register({id:"site-status",label:"服务状态",page:pageName,interval:SENSOR_REFRESH_MS,
    priority:10,hidden:"pause",enabled:function () { return serverOnline; },
    disabledReason:function () { return "公开页面不请求本机状态"; },run:refreshStatus});
  const sensorJob = sensors ? scheduler.register({id:"sensors-latest",label:"现实感知",page:pageName,
    interval:SENSOR_REFRESH_MS,hidden:"pause",enabled:function () { return !serverOnline || statusChecked; },
    disabledReason:function () { return '等待服务状态'; },run:refreshSensors}) : null;
  if (sensorSourceToggle && sensorJob) sensorSourceToggle.addEventListener("click", function () {
    if (!serverOnline || !backendReady || !call(admin,"token")) return;
    const mode = sensorMode === "public" ? "local" : "public";
    rememberSensorMode(mode);
    setSensorMode(mode);
    sensorSourceToggle.textContent = sensorMode === "local" ? "查看公开快照" : "查看本机实时";
    void sensorJob.refresh({rerun:true});
  });
  if (chat && !serverOnline) scheduler.register({id:"public-config",label:"公开对话配置",page:pageName,
    interval:CONFIG_REFRESH_MS,hidden:"pause",run:function () { return chat.instance.refreshPublicConfig(); }});
  if (gpt && !serverOnline) scheduler.register({id:"public-gpt",label:"模型对话状态",page:pageName,
    interval:CONFIG_REFRESH_MS,hidden:"pause",run:function () { return gpt.instance.refreshStatus(); }});
  if (consultations) scheduler.register({id:"consultations",label:"咨询记录",page:pageName,
    interval:SENSOR_REFRESH_MS,requiresAuth:true,hidden:"pause",run:function () { return consultations.instance.refresh(); }});
  const tianxinJob = tianxin && serverOnline ? scheduler.register({id:"tianxin-turn",label:"天心回合",page:pageName,
    interval:15000,requiresAuth:true,hidden:"pause",run:function () { return tianxin.instance.refresh(); }}) : null;
  if (tianxinRoot && chat && serverOnline) scheduler.register({id:"tianxin-dialogue",label:"天心对话",page:pageName,
    interval:2500,requiresAuth:true,hidden:"pause",run:refreshTianxinDialogue});

  call(sensors,"render",[]);
  call(services,"update",null);
  syncContext();
  for (const module of [admin,chat,gpt,gptSettings,consultations,audio,sensorOta,flitime,launcher,bridge,activity,heartbeats,collectors]) call(module,"start");
  if (!serverOnline) setStatus(false,sensors ? "公开感知" : "公开访问");
  scheduler.start();
  document.addEventListener("visibilitychange",function () { syncContext(); });
  if (window.addEventListener) {
    window.addEventListener("online",function () { syncContext(true); });
    window.addEventListener("offline",function () { syncContext(); });
    window.addEventListener("pagehide",function (event) {
      call(tianxin,'setAuthenticated',false);
      if (event && event.persisted) {
        scheduler.reconcile({hidden:true,online:false});
        call(heartbeats,'clearPrivate');
        return;
      }
      scheduler.dispose();
      for (const module of [gpt,gptSettings,consultations,audio,sensorOta,flitime,activity,sensors,launcher,bridge,heartbeats,collectors]) call(module,"dispose");
    });
    window.addEventListener('pageshow',function (event) { if (event.persisted) syncContext(true); });
  }
})();
