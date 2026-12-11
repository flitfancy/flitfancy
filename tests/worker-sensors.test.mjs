import assert from "node:assert/strict";
import worker from "../cloudflare/worker.js";
import { SqliteD1 } from "./worker-sqlite-d1.mjs";

const credential = "sensor-history-fixture-0123456789abcdef";
const env = {ADMIN_TOKEN: credential, DB: new SqliteD1()};
const headers = {Authorization: "Bearer " + credential, "Content-Type": "application/json"};
const read = () => worker.fetch(new Request(
  "https://api.flitfancy.com/sensors/history?channel=CH0&hours=1", {headers}
), env);
const send = rows => worker.fetch(new Request("https://api.flitfancy.com/admin/sensors-history", {
  method: "POST", headers, body: JSON.stringify({rows}),
}), env);

const realNow = Date.now;
let now = Date.parse("2026-11-26T16:30:00Z"); // 00:30 at the sampling site.
Date.now = () => now;
try {
  const rows = [
    {channel: "CH0", bucket: "2026-11-26T23:20:00+08:00", n: 1, temp_c: 15},
    {channel: "CH0", bucket: "2026-11-26T23:30:00+08:00", n: 1, temp_c: 16},
    {channel: "CH0", bucket: "2026-11-27T00:00:00+08:00", n: 1, temp_c: 17},
    {channel: "CH0", bucket: "2026-11-26T16:10:00Z", n: 1, temp_c: 18},
  ];
  assert.equal((await send(rows.slice(0, 2))).status, 200);
  assert.equal((await send(rows.slice(2))).status, 200);
  assert.equal((await send([{...rows[2], n: 2, temp_c: 19}])).status, 200);
  const response = await read();
  assert.equal(response.status, 200);
  const {buckets} = await response.json();
  assert.deepEqual(buckets, rows.slice(1).map(({channel, ...row}, index) =>
    index === 1 ? {...row, n: 2, temp_c: 19} : row));

  const changedAt = () => env.DB.sqlite.prepare("SELECT updated_ts FROM sensor_history WHERE channel=? AND bucket=?")
    .get(rows[2].channel, rows[2].bucket).updated_ts;
  const firstSync = changedAt();
  const unchanged = [{...rows[2], n: 2, temp_c: 19}];
  now += 5 * 60000;
  assert.equal((await send(unchanged)).status, 200);
  assert.equal(changedAt(), firstSync);
  now += 6 * 3600000;
  assert.equal((await send(unchanged)).status, 200);
  assert.equal(changedAt(), Math.floor(now / 1000));

  const sqlite = env.DB.sqlite;
  const cutoff = Math.floor(now / 1000) - 30 * 3600;
  const insert = sqlite.prepare("INSERT INTO sensor_history VALUES (?, ?, 1, '{}', ?)");
  insert.run("CH1", "expired", cutoff - 1);
  insert.run("CH1", "at-cutoff", cutoff);
  insert.run("CH1", "fresh", cutoff + 1);
  const savedBuckets = () => sqlite.prepare(
    "SELECT bucket FROM sensor_history WHERE channel = 'CH1' ORDER BY bucket"
  ).all().map(row => row.bucket);

  assert.equal((await send(unchanged)).status, 200);
  assert.deepEqual(savedBuckets(), ["at-cutoff", "expired", "fresh"],
    "an upload must not clean up retained history");

  await worker.scheduled({scheduledTime: now}, env);
  assert.deepEqual(savedBuckets(), ["at-cutoff", "fresh"]);
  await worker.scheduled({scheduledTime: now}, env);
  assert.deepEqual(savedBuckets(), ["at-cutoff", "fresh"], "retrying the same trigger is safe");
  const plan = sqlite.prepare("EXPLAIN QUERY PLAN DELETE FROM sensor_history WHERE updated_ts < ?")
    .get(cutoff);
  assert.match(plan.detail, /USING INDEX idx_sensor_history_updated_ts/);
} finally {
  Date.now = realNow;
  env.DB.sqlite.close();
}
console.log("worker sensor history: idempotent batches, timezone cutoffs and indexed scheduled cleanup passed");
