/* 「存在 → 转置」与天心状态词共用的数据格式。 */
(function (global) {
  "use strict";

  const meta = {
    CH0: {name: "温湿度", sensor: "SHT41"},
    CH1: {name: "气压", sensor: "BMP580"},
    CH2: {name: "光谱", sensor: "AS7341"},
    CH3: {name: "光照 / UV", sensor: "LTR390"},
    CH4: {name: "空气质量", sensor: "SGP41"},
    CH5: {name: "二氧化碳", sensor: "SCD40"},
    CH6: {name: "手表心率", sensor: "BLE"},
    CH7: {name: "按压力", cardName: "压力", sensor: "HSFPAR004A"},
  };
  const snapshotTime = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai",
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit"});
  const shortTime = (time) => Number.isFinite(time) ? snapshotTime.format(time).slice(-8) : "—";

  function formatValue(value, digits) {
    if (value == null || isNaN(Number(value))) return "—";
    return Number(value).toFixed(digits == null ? 1 : digits);
  }

  function rowValues(channel, row, now = Date.now()) {
    if (!row || Number(row.ok) !== 1) return [];
    if (channel === "CH6") {
      return global.FlitFancySensorState.isOnline(row, now) ? [formatValue(row.heart_rate_bpm, 0) + " bpm"] : [];
    }
    if (channel === "CH7") {
      return [formatValue(row.force_raw, 0) + " 原始码", formatValue(row.force_mv, 4) + " mV"];
    }
    if (channel === "CH0") {
      return [formatValue(row.temp_c, 1) + " °C", formatValue(row.rh_pct, 0) + " %RH"];
    }
    if (channel === "CH1") {
      return [formatValue(Number(row.pressure_pa) / 100, 1) + " hPa", formatValue(row.temp_c, 1) + " °C"];
    }
    if (channel === "CH2") {
      return ["CLEAR " + formatValue(row.clear_raw, 0), "NIR " + formatValue(row.nir_raw, 0)];
    }
    if (channel === "CH3") {
      return ["ALS " + formatValue(row.als_raw, 0), "UV " + formatValue(row.uv_raw, 0)];
    }
    if (channel === "CH4") {
      return ["VOC " + formatValue(row.voc_index, 0), "NOx " + formatValue(row.nox_index, 0)];
    }
    if (channel === "CH5") {
      return [formatValue(row.co2_ppm, 0) + " ppm", formatValue(row.temp_c, 1) + " °C"];
    }
    return [];
  }

  function sampleAgeText(row, now) {
    const ageMs = global.FlitFancySensorState.effectiveSampleAgeMs(row, now);
    if (ageMs == null) return "";
    const seconds = Math.max(0, Math.round(ageMs / 1000));
    return seconds < 1 ? "刚刚" : seconds + " 秒前";
  }

  function sensorStateText(row, now = Date.now()) {
    if (!row) return "等待";
    const state = global.FlitFancySensorState;
    if (row.channel === "CH6") {
      if (state.snapshotAgeMs(row, now) > 30000) return "离线 · 感知板快照已停止更新";
      if (state.isOnline(row, now)) return "已连接 · " + sampleAgeText(row, now);
      if (row.hr_state === "no_contact") return "请戴好手表";
      if (Number(row.hr_connected) === 1) return row.hr_state === "waiting" ? "已连接 · 等待心率" : "已连接 · 心率已过期";
      return {starting: "启动中", scanning: "寻找手表", connecting: "连接中",
        subscribing: "订阅心率", retrying: "等待重连", error: "蓝牙暂不可用"}[row.hr_state] || "等待手表";
    }
    if (state.isOnline(row, now)) return sampleAgeText(row, now) || "—";
    return Number(row.ok) === 1 ? "离线 · 快照已停止更新" : "暂无读数";
  }

  function lightDerived(row) {
    if (!row || Number(row.ok) !== 1 || row.als_raw == null || row.uv_raw == null) return "";
    const ambient = Number(row.als_raw);
    const ultraviolet = Number(row.uv_raw);
    if (!Number.isFinite(ambient) || !Number.isFinite(ultraviolet)) return "";
    const state = global.FlitFancySensorState;
    const uvi = state.uviEstimate(ultraviolet);
    return "≈" + Math.round(state.luxEstimate(ambient)) + " lux · UV 指数 " +
      (uvi > 0 && uvi < 0.1 ? "<0.1" : "≈" + uvi.toFixed(1));
  }

  function sensingSnapshot(rows, now = Date.now()) {
    const state = global.FlitFancySensorState;
    const sensorRows = rows.filter(row => row && Object.hasOwn(meta, row.channel));
    const byChannel = new Map(sensorRows.map(row => [row.channel, row]));
    const times = sensorRows.filter(row => row.channel !== "CH6").map(row => Date.parse(row.ts)).filter(Number.isFinite);
    const lines = ["现实感知｜" + shortTime(Math.max(...times))];
    for (const [channel, sensor] of Object.entries(meta)) {
      const row = byChannel.get(channel);
      if (!state.isOnline(row, now)) {
        lines.push(sensor.name + "：" + sensorStateText(row, now));
        continue;
      }
      let values = rowValues(channel, row, now);
      if (channel === "CH1" || channel === "CH5") values = values.slice(0, 1);
      if (channel === "CH2" && row.flicker_hz != null) values.push(state.flickerText(row.flicker_hz));
      if (channel === "CH3") values.push(lightDerived(row));
      lines.push(sensor.name + "：" + values.filter(Boolean).join("、"));
    }
    return lines.join("\n");
  }

  function weatherLabel(code) {
    if (!Number.isInteger(code)) return "—";
    if (code === 0) return "晴";
    if (code === 1 || code === 2) return "多云";
    if (code === 3) return "阴";
    if (code === 45 || code === 48) return "雾";
    if (code >= 95) return "雷阵雨";
    if ((code >= 71 && code <= 77) || code === 85 || code === 86) return "雪";
    if (code >= 51 && code <= 82) return "雨";
    return "天气代码 " + code;
  }

  function reading(value, scale, decimals, unit) {
    return Number.isFinite(value) ? (value / scale).toFixed(decimals) + " " + unit : "—";
  }

  async function readFlitime(request, authorized) {
    const signedOut = {text: "Flitime\n登录管理后查看。"};
    if (!authorized()) return signedOut;
    const results = await Promise.allSettled(["device", "weather", "weather/days", "oracle"].map(
      path => request("/api/flitime/" + path),
    ));
    if (!authorized()) return signedOut;
    const [device, current, daily, history] = results.map(result => result.status === "fulfilled" ? result.value : null);
    const hostTime = Number.isFinite(device?.host_epoch_ms) ? device.host_epoch_ms : Date.now();
    const deviceTime = shortTime(device?.device_epoch_ms);
    const lines = ["Flitime", "时间｜" + deviceTime + "　设备时钟 " + deviceTime];
    const feed = current?.weather;
    if (feed) {
      const details = feed.details || {};
      lines.push(`天气｜${shortTime(feed.observed_at * 1000)}　上海临港，${weatherLabel(feed.weather_code)}，` +
        `${reading(feed.temp_tenths, 10, 1, "°C")}，体感 ${reading(details.feels_tenths, 10, 1, "°C")}，` +
        `湿度 ${reading(details.humidity_percent, 1, 0, "%")}，风速 ${reading(details.wind_tenths_kmh, 10, 1, "km/h")}，` +
        `降水率 ${reading(feed.rain_rate_deci_mmh, 10, 1, "mm/h")}。`);
    } else lines.push("天气｜—　暂时无法读取。");
    if (daily) {
      const stamp = daily.synced_epoch_ms ?? daily.fetched_at * 1000;
      const days = ["昨天", "今天预报", "明天预报"].map((label, index) => {
        const day = snapshotTime.format(hostTime + (index - 1) * 86400000).slice(0, 10);
        const record = (index === 0 ? daily.past : daily.forecast)?.find(item => item.day === day);
        if (!record) return label + " —";
        return `${label}${weatherLabel(record.code)}，日均 ${reading(record.temp_tenths, 10, 1, "°C")}，` +
          `降雨量 ${reading(record.rain_tenths_mm, 10, 1, "mm")}`;
      });
      const source = Number.isFinite(daily.synced_epoch_ms) ? " 同步" : " 获取";
      lines.push(`逐日天气｜${shortTime(stamp)}${source}　${days.join("；")}。`);
    } else lines.push("逐日天气｜—　暂时无法读取。");
    const record = history?.records?.[0];
    lines.push(record ? `卦象｜${shortTime(Date.parse(record.cast_at))}　${record.name}` +
      (record.changed_name ? " → " + record.changed_name : "") :
      "卦象｜—　" + (history ? "暂无本机记录。" : "暂时无法读取。"));
    return {hostTime, text: lines.join("\n")};
  }

  function compose(sensing, flitime, capturedAt) {
    const hostTime = flitime?.hostTime ?? capturedAt;
    const text = "本机时间：" + snapshotTime.format(hostTime) + " +08:00\n\n" +
      sensing + "\n\n" + (flitime?.text || "Flitime\n暂时无法读取。");
    return {text, at: new Date(hostTime).toISOString()};
  }

  global.FlitFancyPresenceTranspose = {meta, formatValue, rowValues, sensorStateText, lightDerived,
    sensingSnapshot, weatherLabel, reading, readFlitime, compose};
})(window);
