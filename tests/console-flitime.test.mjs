import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const presence = fs.readFileSync(new URL("../docs/presence.html", import.meta.url), "utf8");
const consolePage = fs.readFileSync(new URL("../docs/console.html", import.meta.url), "utf8");
const sensorPosition = presence.indexOf('id="sensor-panel"');
const flitimePosition = presence.indexOf('id="flitime-panel"');
const audioPosition = presence.indexOf('id="audio-panel"');
assert(sensorPosition >= 0 && flitimePosition > sensorPosition && audioPosition > flitimePosition,
  "Flitime belongs between reality sensing and audio on the presence page");
assert.match(presence.slice(sensorPosition, flitimePosition), /<dialog[^>]+id="sensor-preview"/);
assert.match(presence, /data-flitime="form"/);
assert.match(presence, /assets\/console-bridge\.css\?v=/);
assert.match(presence, /assets\/console-flitime\.js\?v=/);
assert.doesNotMatch(consolePage, /data-flitime="form"|assets\/console-flitime\.js\?v=/);

assert.match(presence, /data-role="flitime-ota-toggle"/);
assert.match(presence, /data-flitime="settings" hidden/);
assert.match(presence, /data-flitime="weather-toggle"\s+aria-expanded="false"/);
assert.match(presence, /data-flitime="oracle-toggle"\s+aria-expanded="false"/);
assert.doesNotMatch(presence.slice(flitimePosition, audioPosition), /打开设备页|\bFT\b|oracle-select/);
for (const action of ["time-send", "time-read", "weather-send", "oracle-sync"]) {
  assert(presence.includes('data-flitime="' + action + '"'), action);
}

const elements = new Map();
function query(selector) {
  if (!elements.has(selector)) elements.set(selector, {
    dataset: {}, value: "", hidden: false, textContent: "", handlers: {},
    addEventListener(name, fn) { this.handlers[name] = fn; },
    setAttribute(name, value) { this[name] = value; },
    focus() {},
    scrollIntoView() {},
    replaceChildren() {},
  });
  return elements.get(selector);
}
const element = name => query('[data-flitime="' + name + '"]');
const saved = "192.168.10.55";
let admin = false;
let reportDevice;
const snapshotAt = Date.parse("2026-11-20T09:51:55+08:00");
let snapshotDays = null;
const deviceStatus = {host: saved, board_connected: true, weather_push_supported: true,
  device_epoch_ms: Date.now(), wifi_rssi: -56, firmware_version: "0.1.111"};
const requests = [];
const window = {
  performance: {now: () => 0}, setInterval: () => 1, clearInterval() {},
};
vm.runInNewContext(fs.readFileSync(new URL("../docs/assets/presence-transpose.js", import.meta.url), "utf8"), {window});
vm.runInNewContext(fs.readFileSync(new URL("../docs/assets/console-flitime.js", import.meta.url), "utf8"), {
  window,
  document: {},
});
const module = window.FlitFancyConsoleFlitime.create({
  query, isAdmin: () => admin, isServerOnline: () => true,
  ota: {create: options => {
    reportDevice = options.onStatus;
    return {busy: () => false, start() {}, clearPrivate() {}, refresh: () => reportDevice(deviceStatus)};
  }},
  request: async (path, options) => {
    requests.push([path, options?.body ? JSON.parse(options.body) : null]);
    if (path.endsWith("/device") && !options?.body) return {...deviceStatus, host_epoch_ms: snapshotAt, device_epoch_ms: snapshotAt};
    if (path.endsWith("/time")) return {ok: true, panel_source: "device", panel_epoch_ms: Date.now()};
    if (path.endsWith("/weather")) return {ok: true, weather: {
      temp_tenths: 171, weather_code: 0, details: {humidity_percent: 50}, observed_at: 1795123800,
    }};
    if (path.endsWith("/weather/days")) return snapshotDays || {ok: true, fetched_at: 1795123800, synced_epoch_ms: null, past: [], forecast: []};
    return {ok: true, host: saved, count: 0, records: []};
  },
});
module.start();
assert.equal(element("modules").hidden, true);
const submit = () => element("form").handlers.submit({ preventDefault() {} });
await submit();
assert.equal(requests.length, 0);
assert.match((await module.readSnapshot()).text, /登录管理后查看/);
assert.equal(requests.length, 0, "匿名预览不请求 Flitime 私有数据");
admin = true;
element("ip").value = "192.168.10.55/path";
await submit();
assert.match(element("message").textContent, /IP/);
assert.equal(requests.length, 0);
element("ip").value = saved;
await submit();
assert.deepEqual(requests[0], ["/api/flitime/device", {host: saved}]);
assert.equal(element("signal").textContent, "Wi-Fi -56 dBm");
reportDevice({...deviceStatus, wifi_rssi: null, firmware_version: "0.1.110"});
assert.equal(element("signal").hidden, false, "keep the indicator visible while RSSI is unavailable");
assert.equal(element("signal").textContent, "Wi-Fi 信号 —");
reportDevice({...deviceStatus, board_connected: false});
assert.equal(element("signal").textContent, "Wi-Fi 信号 —", "an offline device cannot show an old RSSI");
reportDevice(deviceStatus);
assert.equal(element("modules").hidden, false);
assert.equal(element("settings").hidden, true);
await element("weather-retry").handlers.click();
element("weather-toggle").handlers.click();
await new Promise(resolve => setImmediate(resolve));
assert.equal(element("weather-humidity").textContent, "50 %");
assert.equal(element("weather-details").hidden, false);
assert.match(element("weather-days-status").textContent, /待同步/);
element("oracle-toggle").handlers.click();
assert.equal(element("oracle-details").hidden, false);
assert.equal(element("weather-details").hidden, true);
assert.ok(!requests.some(([path, body]) => path === "/api/flitime/weather" && body), "Viewing weather cannot start a browser push");
await element("time-read").handlers.click();
await element("time-send").handlers.click();
assert.deepEqual(requests.filter(([path]) => path.endsWith("/time")).map(([, body]) => body.direction),
  ["from_device", "to_device"]);
snapshotDays = {synced_epoch_ms: snapshotAt - 900000, past: [{day: "2026-11-19", code: 3, temp_tenths: 87, rain_tenths_mm: 0}],
  forecast: [{day: "2026-11-20", code: 1, temp_tenths: 81, rain_tenths_mm: 0}, {day: "2026-11-21", code: 0, temp_tenths: 87, rain_tenths_mm: 0}]};
const firstSnapshotRequest = requests.length;
const snapshot = await module.readSnapshot();
assert.equal(snapshot.hostTime, snapshotAt);
assert.match(snapshot.text, /时间｜09:51:55　设备时钟 09:51:55/);
assert.match(snapshot.text, /逐日天气｜09:36:55 同步　昨天阴，日均 8\.7 °C/);
assert.match(snapshot.text, /今天预报多云，日均 8\.1 °C/);
assert.deepEqual(requests.slice(firstSnapshotRequest), ["device", "weather", "weather/days", "oracle"].map(path => ["/api/flitime/" + path, null]));
admin = false;
module.clearPrivate();
assert.equal(element("modules").hidden, true);
assert.equal(element("signal").hidden, true);
assert.equal(element("weather-details").hidden, true);
assert.equal(element("oracle-details").hidden, true);
console.log("Flitime placement, hidden connection settings, weather details, private data and clock directions passed");
