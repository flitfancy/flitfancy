(function (global) {
  "use strict";

  function localIp(value) {
    const parts = value.split(".");
    if (parts.length !== 4 || parts.some(part => !/^(0|[1-9][0-9]{0,2})$/.test(part) || Number(part) > 255)) return false;
    const [a, b] = parts.map(Number);
    return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
  }

  function create(opts) {
    const {weatherLabel, reading, readFlitime} = global.FlitFancyPresenceTranspose;
    const find = name => opts.query('[data-flitime="' + name + '"]');
    const ip = find("ip"), message = find("message"), connection = find("connection");
    const settings = find("settings"), weatherDetails = find("weather-details"), oracleDetails = find("oracle-details");
    const formatter = new Intl.DateTimeFormat("zh-CN", {year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
    const weatherTime = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    let host = "", device = null, clock = null, weather = null, sentWeather = null, archive = null;
    let revision = 0, archiveRequest = 0, pending = "", archiveBefore = null;
    let archiveLoading = false, weatherReading = false, weatherFeedError = "";
    let weatherDays = null, daysReading = false, daysError = "", expanded = "";
    let syncJob = null, weatherJob = null, daysJob = null, clockTimer = null;
    const authorized = () => opts.isServerOnline() && opts.isAdmin();
    const connected = () => Boolean(device?.board_connected);
    const post = (path, data) => opts.request("/api/flitime/" + path, {
      method: "POST", body: JSON.stringify(data), timeoutMs: path === "weather" ? 30000 : 19000,
    });
    const formatTime = epoch => Number.isFinite(epoch) ? formatter.format(epoch) : "—";
    const showMessage = (kind, content) => find(kind + "-message").textContent = content;

    const ota = opts.ota.create({
      query: opts.query, request: opts.request, scheduler: opts.scheduler,
      isServerOnline: opts.isServerOnline, isAdmin: opts.isAdmin, onLoginRequired: opts.onLoginRequired,
      onStatus: updateDevice, onBusyChange: render,
      target: {
        role: "flitime-ota", name: "Flitime", fileName: "Flitime", route: "/api/flitime",
        jobId: "flitime-device", prefixBytes: 288, refreshClosed: true,
        uploadPath: value => "/api/flitime/firmware?host=" + encodeURIComponent(value.host),
        confirmed: (value, result) => value.host === result.host && value.ota_confirmed === true &&
          value.boot_partition === result.expected_partition && value.firmware_version === result.expected_version,
      },
    });
    const busy = () => Boolean(pending) || ota.busy();

    function toggleSettings(open) {
      settings.hidden = !open;
      connection.setAttribute("aria-expanded", String(open));
      if (open) { ip.value = host; ip.focus(); }
    }

    function setExpanded(name) {
      expanded = name;
      weatherDetails.hidden = name !== "weather";
      oracleDetails.hidden = name !== "oracle";
      for (const kind of ["weather", "oracle"]) {
        find(kind + "-toggle").setAttribute("aria-expanded", String(name === kind));
      }
    }

    function tick() {
      const elapsed = clock ? global.performance.now() - clock.at : 0;
      for (const name of ["host", "device", "panel"]) {
        const el = find(name + "-clock");
        const time = clock?.[name + "_epoch_ms"];
        const estimate = Number.isFinite(time) ? time + elapsed : null;
        el.textContent = formatTime(estimate);
        el.dateTime = estimate === null ? "" : new Date(estimate).toISOString();
      }
    }

    function readSnapshot() {
      const epoch = revision;
      return readFlitime(opts.request, () => epoch === revision && authorized());
    }

    function renderWeather() {
      find("weather-value").textContent = weather ? weatherLabel(weather.weather_code) + " · " +
        reading(weather.temp_tenths, 10, 1, "°C") : weatherReading ? "正在获取" : "上海临港";
      find("weather-feels").textContent = reading(weather?.details?.feels_tenths, 10, 1, "°C");
      find("weather-humidity").textContent = reading(weather?.details?.humidity_percent, 1, 0, "%");
      find("weather-wind").textContent = reading(weather?.details?.wind_tenths_kmh, 10, 1, "km/h");
      find("weather-rain").textContent = reading(weather?.rain_rate_deci_mmh, 10, 1, "mm/h");
      const date = find("weather-observed");
      const observed = weather?.observed_at;
      date.textContent = Number.isFinite(observed) ? weatherTime.format(observed * 1000) : "—";
      date.dateTime = Number.isFinite(observed) ? new Date(observed * 1000).toISOString() : "";
      find("weather-detail").textContent = connected() && !device.weather_days_push_supported ?
        "升级 Flitime 固件后可接收逐日天气" : sentWeather ?
          "当前天气最近同步 · " + weatherTime.format(sentWeather.sent_epoch_ms) : "";
      showMessage("weather-feed", weatherFeedError);
      find("weather-retry").hidden = !weatherFeedError;
      find("weather-retry").disabled = weatherReading;
    }

    function renderWeatherDaysStatus() {
      const status = find("weather-days-status");
      const syncedAt = weatherDays?.synced_epoch_ms;
      let label = "正在读取逐日数据…";
      if (weatherDays) {
        label = Number.isFinite(syncedAt)
          ? (device?.host_weather_days_at === weatherDays.fetched_at ? "Flitime 已接收 · " : "上次设备确认 · ") +
            weatherTime.format(syncedAt)
          : "待同步 · Open-Meteo 提供的逐日数据";
      }
      if (daysError) label = weatherDays ? label + " · " + daysError : daysError;
      if (status.textContent !== label) status.textContent = label;
    }

    function updateWeatherDays(value) {
      const before = weatherDays;
      weatherDays = value;
      if (!value || value.fetched_at !== before?.fetched_at || value.synced_epoch_ms !== before?.synced_epoch_ms) {
        for (const range of ["past", "forecast"]) {
          const days = value?.[range] || [];
          find("weather-" + range + "-count").textContent = days.length + " 天";
          const displayed = range === "past" ? [...days].reverse() : days;
          find("weather-" + range).replaceChildren(...displayed.map(record => {
            const row = document.createElement("tr");
            const cells = [record.day, weatherLabel(record.code), reading(record.temp_tenths, 10, 1, "°C"),
              reading(record.rain_tenths_mm, 10, 1, "mm")];
            for (const text of cells) {
              const cell = document.createElement("td");
              cell.textContent = text;
              row.append(cell);
            }
            return row;
          }));
        }
      }
      find("weather-days-list").hidden = !value;
      renderWeatherDaysStatus();
    }

    function render() {
      const auth = authorized(), isConnected = connected(), waiting = busy();
      connection.hidden = !auth;
      connection.disabled = waiting;
      connection.dataset.connected = String(auth && isConnected);
      connection.textContent = ota.busy() ? "升级中" : isConnected ? "已连接" : host ? "设备离线" : "连接设置";
      connection.setAttribute("aria-label", host ? "Flitime " + connection.textContent + "，连接设置" : "Flitime 连接设置");
      const signal = find("signal"), version = find("version");
      const signalReported = isConnected && Number.isFinite(device?.wifi_rssi);
      signal.hidden = !auth;
      signal.textContent = signalReported ? "Wi-Fi " + device.wifi_rssi + " dBm" : "Wi-Fi 信号 —";
      signal.title = signalReported ? "Flitime 的 Wi-Fi 接收信号强度" :
        isConnected ? "当前固件未回报信号强度" : "等待 Flitime 连接";
      version.hidden = !auth || !isConnected || !device.firmware_version;
      version.textContent = device?.firmware_version ? "v" + device.firmware_version : "";
      find("connect").disabled = waiting;
      opts.query('[data-role="flitime-ota-toggle"]').hidden = !auth;
      find("modules").hidden = !auth;
      find("time-send").disabled = !auth || !isConnected || waiting;
      find("time-read").disabled = find("time-send").disabled || !Number.isFinite(device?.device_epoch_ms);
      find("weather-send").disabled = !auth || !isConnected || waiting || device.weather_push_supported !== true;
      find("oracle-sync").disabled = !auth || !isConnected || waiting;
      find("panel-source").textContent = clock?.panel_source === "device" ? "面板 · Flitime" : "面板时钟";
      find("oracle-count").textContent = archive ? archive.count + " 条记录" : "本机历史";
      const empty = find("oracle-empty");
      empty.hidden = Boolean(archive?.records.length) && !archive?.damaged;
      const damaged = archive?.damaged ? archive.damaged + " 条记录损坏，无法读取" : "";
      empty.textContent = damaged || (archiveLoading ? "正在读取本机记录…" :
        !host ? "连接 Flitime 后可同步历史" : archive ? "还没有卦象记录" : "");
      find("oracle-older").disabled = find("oracle-newest").disabled = archiveLoading;
      renderWeather();
      renderWeatherDaysStatus();
      tick();
    }

    function oracleRow(record) {
      const row = document.createElement("li");
      row.className = "flitime-oracle-record";
      const lines = document.createElement("span");
      lines.className = "flitime-hexagram";
      lines.setAttribute("aria-hidden", "true");
      for (let index = 5; index >= 0; index--) {
        const line = document.createElement("span");
        line.classList.toggle("yin", (record.bits & (1 << index)) === 0);
        line.classList.toggle("moving", (record.moving & (1 << index)) !== 0);
        lines.append(line);
      }
      const text = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = record.name;
      text.append(name);
      if (record.changed_name) {
        const changed = document.createElement("p");
        changed.className = "flitime-detail";
        changed.textContent = "变卦 · " + record.changed_name;
        text.append(changed);
      }
      const date = document.createElement(record.cast_at ? "time" : "span");
      date.className = "flitime-detail";
      if (record.cast_at) date.dateTime = record.cast_at;
      date.textContent = record.cast_at ? record.cast_at.slice(0, 19).replace("T", " ") : "时间未记录";
      row.append(lines, text, date);
      return row;
    }

    function updateArchive(value, before) {
      const list = find("oracle-history");
      const scroll = before === archiveBefore ? list.scrollTop : 0;
      archive = value;
      archiveBefore = before;
      list.replaceChildren(...(value?.records || []).map(oracleRow));
      list.hidden = !value?.records.length;
      list.scrollTop = scroll;
      find("oracle-older").hidden = !Number.isInteger(value?.before);
      find("oracle-newest").hidden = before === null;
      if (before === null) {
        const latest = value?.records[0];
        const preview = find("oracle-preview");
        preview.replaceChildren(...(latest ? [oracleRow(latest)] : []));
        preview.hidden = !latest;
        find("oracle-preview-empty").hidden = Boolean(latest);
      }
      render();
    }

    async function readArchive(before = null) {
      const epoch = revision, address = host, requestId = ++archiveRequest;
      if (!authorized() || !address) return;
      archiveLoading = true;
      render();
      try {
        const suffix = before === null ? "" : "?before=" + before;
        const value = await opts.request("/api/flitime/oracle" + suffix);
        if (epoch === revision && requestId === archiveRequest && authorized() &&
          host === address && value.host === address) updateArchive(value, before);
      } catch (error) {
        if (epoch === revision && requestId === archiveRequest && authorized() && host === address) showMessage("oracle", error.message);
      } finally {
        if (epoch === revision && requestId === archiveRequest && host === address) {
          archiveLoading = false;
          render();
        }
      }
    }

    function updateWeather(next) {
      if (next && (!weather || next.observed_at >= weather.observed_at)) weather = next;
    }

    async function readWeather() {
      if (!authorized() || weatherReading) return {skipped: true};
      const epoch = revision;
      weatherReading = true;
      weatherFeedError = "";
      renderWeather();
      try {
        const result = await opts.request("/api/flitime/weather");
        if (epoch !== revision || !authorized()) return {skipped: true};
        updateWeather(result.weather);
        return {ok: true};
      } catch (error) {
        if (epoch === revision && authorized()) {
          weatherFeedError = error.status === 404 ? "重新加载本机服务后可读取天气" : error.message;
        }
        return {ok: false, status: error.status};
      } finally {
        if (epoch === revision) { weatherReading = false; renderWeather(); }
      }
    }

    async function readWeatherDays() {
      if (!authorized() || daysReading) return {skipped: true};
      const epoch = revision, address = host;
      daysReading = true;
      try {
        const result = await opts.request("/api/flitime/weather/days");
        if (epoch !== revision || address !== host || !authorized()) return {skipped: true};
        daysError = "";
        updateWeatherDays(result);
        return {ok: true};
      } catch (error) {
        if (epoch === revision && address === host && authorized()) {
          daysError = error.status === 404 ? "重新加载本机服务后可读取逐日天气" : error.message;
          renderWeatherDaysStatus();
        }
        return {ok: false, status: error.status};
      } finally {
        if (epoch === revision) daysReading = false;
      }
    }

    function updateDevice(value) {
      if (!authorized()) return;
      const address = value?.host ?? host;
      const addressChanged = address !== host;
      if (addressChanged) {
        host = address;
        sentWeather = null;
        daysError = "";
        updateWeatherDays(null);
        archiveLoading = false;
        ip.value = address;
        updateArchive(null, null);
        if (host) void readArchive();
      }
      if (device?.firmware_version !== value?.firmware_version && value?.board_connected) sentWeather = null;
      device = value;
      clock = value ? {...value, at: global.performance.now()} : null;
      if (value?.weather && (!sentWeather || value.weather.sent_epoch_ms >= sentWeather.sent_epoch_ms)) {
        sentWeather = value.weather;
        updateWeather(value.weather);
      }
      if (!pending) message.textContent = value?.error || (value ? "" : "本机 Flitime 服务暂不可用");
      render();
      opts.scheduler?.reconcile();
      if (addressChanged && expanded === "weather" && daysJob) void daysJob.refresh({rerun: true});
    }

    async function perform(kind, task) {
      if (!authorized() || busy()) return {skipped: true};
      const epoch = revision;
      pending = kind;
      render();
      const tell = text => {
        if (epoch !== revision || !authorized()) return;
        if (kind === "connection") message.textContent = text;
        else showMessage(kind, text);
      };
      try {
        await task(tell, () => epoch === revision && authorized());
        return {ok: true};
      } catch (error) {
        tell(error.message);
        return {ok: false, status: error.status};
      } finally {
        if (epoch === revision) { pending = ""; render(); }
      }
    }

    async function connect(event) {
      event.preventDefault();
      if (!authorized()) return;
      const address = ip.value.trim();
      if (!localIp(address)) { message.textContent = "请输入设备屏幕显示的局域网 IP。"; return; }
      const result = await perform("connection", async (tell, current) => {
        tell("正在连接 Flitime…");
        await post("device", {host: address});
        if (!current()) return;
        ota.clearPrivate();
        await ota.refresh();
        if (!current()) return;
        tell(device?.error || (connected() ? "" : "地址已保存，等待 Flitime 上线。"));
      });
      if (result.ok && authorized() && connected()) {
        toggleSettings(false);
        connection.focus();
        void syncJob?.refresh({rerun: true});
      }
      return result;
    }

    function syncTime(direction) {
      return perform("time", async (tell, current) => {
        tell("正在校时…");
        const result = await post("time", {host, direction});
        if (!current()) return;
        if (direction === "from_device") {
          clock = {...clock, ...result, at: global.performance.now()};
          tell("面板时钟已按 Flitime 校准。");
        } else {
          tell("已发送本机时间。");
        }
        await ota.refresh();
      });
    }

    function pushWeather() {
      return perform("weather", async (tell, current) => {
        tell("正在同步天气…");
        const result = await post("weather", {host});
        if (!current()) return;
        sentWeather = result.weather;
        updateWeather(result.weather);
        weatherFeedError = "";
        tell(result.days_synced ? "逐日天气已从 Flitime 读回确认。" : "当前天气已同步。");
        if (daysJob) void daysJob.refresh({rerun: true});
        else await readWeatherDays();
      });
    }

    function syncOracle(automatic = false) {
      return perform("oracle", async (tell, current) => {
        tell("正在读取 Flitime 卦象…");
        let added = 0, result;
        do {
          result = await post("oracle", {host});
          if (!current()) return;
          added += result.added;
          if (result.more && !automatic) tell("已收录 " + added + " 条，继续读取…");
        } while (result.more && !automatic);
        await readArchive(archiveBefore);
        tell(result.more ? "本批收录 " + added + " 条。" : added ? "已同步 " + added + " 条。" : "已是最新记录。");
      });
    }

    async function syncNewOracle() {
      if (!authorized() || !connected() || busy()) return {skipped: true};
      if (device.device_history_count > (archive?.count || 0)) return syncOracle(true);
      return {ok: true};
    }

    function clearPrivate() {
      revision++;
      host = pending = "";
      device = clock = weather = sentWeather = null;
      archiveLoading = weatherReading = daysReading = false;
      weatherFeedError = daysError = "";
      setExpanded("");
      updateWeatherDays(null);
      ip.value = "";
      toggleSettings(false);
      message.textContent = "";
      for (const kind of ["time", "weather", "oracle"]) showMessage(kind, "");
      ota.clearPrivate();
      updateArchive(null, null);
    }

    function start() {
      find("form").addEventListener("submit", connect);
      connection.addEventListener("click", () => {
        if (authorized() && !busy()) toggleSettings(settings.hidden);
      });
      find("time-send").addEventListener("click", () => syncTime("to_device"));
      find("time-read").addEventListener("click", () => syncTime("from_device"));
      find("weather-send").addEventListener("click", () => pushWeather());
      const refreshWeather = () => weatherJob ? weatherJob.refresh() : readWeather();
      find("weather-retry").addEventListener("click", refreshWeather);
      for (const kind of ["weather", "oracle"]) find(kind + "-toggle").addEventListener("click", () => {
        if (!authorized()) return;
        setExpanded(expanded === kind ? "" : kind);
        opts.scheduler?.reconcile();
        if (expanded === "weather") {
          if (daysJob) void daysJob.refresh();
          else void readWeatherDays();
          weatherDetails.scrollIntoView({block: "nearest"});
        } else if (expanded === "oracle") {
          if (!archive && !archiveLoading) void readArchive();
          oracleDetails.scrollIntoView({block: "nearest"});
        }
      });
      find("oracle-sync").addEventListener("click", () => syncOracle());
      find("oracle-older").addEventListener("click", () => {
        if (Number.isInteger(archive?.before)) return readArchive(archive.before);
      });
      find("oracle-newest").addEventListener("click", () => readArchive());
      ota.start();
      weatherJob = opts.scheduler?.register({
        id: "flitime-weather", label: "Flitime 本机天气", page: "presence", interval: 900000,
        requiresAuth: true, hidden: "pause", enabled: authorized, run: readWeather,
      });
      daysJob = opts.scheduler?.register({
        id: "flitime-weather-days", label: "Flitime 逐日天气", page: "presence", interval: 30000,
        requiresAuth: true, hidden: "pause", enabled: () => authorized() && expanded === "weather", run: readWeatherDays,
      });
      syncJob = opts.scheduler?.register({
        id: "flitime-sync", label: "Flitime 卦象", page: "presence", interval: 30000,
        requiresAuth: true, hidden: "pause", enabled: connected, disabledReason: () => "等待 Flitime 连接",
        run: syncNewOracle,
      });
      clockTimer = global.setInterval(() => { if (authorized() && !document.hidden) tick(); }, 500);
      render();
    }

    function dispose() {
      global.clearInterval(clockTimer);
      weatherJob?.unregister();
      daysJob?.unregister();
      syncJob?.unregister();
      clearPrivate();
      ota.dispose();
    }

    return {start, clearPrivate, dispose, readSnapshot, setAuthenticated: render};
  }

  global.FlitFancyConsoleFlitime = {create};
})(window);
