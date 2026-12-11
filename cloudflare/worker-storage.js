// 建表/迁移记忆化：每个 isolate 每种 DDL 或迁移只执行一次，消除每请求写放大。
const ddlCaches = new WeakMap();

function runOnce(env, key, work) {
  if (!env.DB) return Promise.resolve(false);
  let ddlCache = ddlCaches.get(env.DB);
  if (!ddlCache) {
    ddlCache = new Map();
    ddlCaches.set(env.DB, ddlCache);
  }
  if (!ddlCache.has(key)) {
    ddlCache.set(key, Promise.resolve().then(work).then(() => true).catch((error) => {
      ddlCache.delete(key);
      throw error;
    }));
  }
  return ddlCache.get(key);
}

export function runDdlOnce(env, sql) {
  return runOnce(env, sql, () => env.DB.prepare(sql).run());
}

// 独立保留已接受版本：公开正文 DELETE 后也不能让旧发布请求重新创建它。
const TABLE_CONTENT_SYNC_VERSIONS = `CREATE TABLE IF NOT EXISTS content_sync_versions(
      resource TEXT NOT NULL,
      uid TEXT NOT NULL,
      sync_revision INTEGER NOT NULL,
      mutation_token TEXT NOT NULL,
      mutation_digest TEXT,
      PRIMARY KEY(resource, uid)
    )`;

async function hasColumn(env, table, name) {
  const columns = await env.DB.prepare(`PRAGMA table_info(${table})`).all();
  return (columns.results || []).some(column => column.name === name);
}

function ensureContentSyncTable(env) {
  return runOnce(env, "content_sync_versions:digest", async () => {
    await env.DB.prepare(TABLE_CONTENT_SYNC_VERSIONS).run();
    if (await hasColumn(env, "content_sync_versions", "mutation_digest")) return;
    try {
      await env.DB.prepare("ALTER TABLE content_sync_versions ADD COLUMN mutation_digest TEXT").run();
    } catch (error) {
      if (!await hasColumn(env, "content_sync_versions", "mutation_digest")) throw error;
    }
  });
}

/**
 * D1 batch 是事务。版本认领、正文写入/撤下及回执读数必须在同一 batch，
 * 不能先 SELECT 再在另一次请求中写正文（两个 Worker isolate 会交错）。
 * mutation_token 只授权本次成功认领的请求；相同版本重试不再改写正文。
 * 旧客户端用版本 0，只有尚未接受正版本的记录允许继续接收旧协议。
 */
export async function applyContentSync(env, resource, uid, revision, mutation, mutations, condition = null) {
  await ensureContentSyncTable(env);
  const bytes = new TextEncoder().encode(JSON.stringify(mutation));
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const digest = Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
  const token = crypto.randomUUID();
  const gate = `EXISTS (SELECT 1 FROM content_sync_versions
    WHERE resource = ? AND uid = ? AND mutation_token = ?)`;
  const gateValues = [resource, uid, token];
  const statements = [env.DB.prepare(
    `INSERT INTO content_sync_versions(resource, uid, sync_revision, mutation_token, mutation_digest)
     SELECT ?,?,?,?,? WHERE ${condition ? condition.sql : "1"}
     ON CONFLICT(resource, uid) DO UPDATE SET
       sync_revision = excluded.sync_revision,
       mutation_token = excluded.mutation_token,
       mutation_digest = excluded.mutation_digest
     WHERE excluded.sync_revision > content_sync_versions.sync_revision
        OR (excluded.sync_revision = 0 AND content_sync_versions.sync_revision = 0)`
  ).bind(resource, uid, revision, token, digest, ...(condition ? condition.values : [])),
  ...mutations(gate, gateValues),
  env.DB.prepare(
    "SELECT sync_revision, mutation_token, mutation_digest FROM content_sync_versions WHERE resource = ? AND uid = ?"
  ).bind(resource, uid)];
  const results = await env.DB.batch(statements);
  const current = results[results.length - 1].results?.[0];
  const currentRevision = current?.sync_revision ?? 0;
  return {
    sync_revision: currentRevision,
    // Legacy positive revisions without a digest cannot certify a replay.
    accepted: currentRevision === revision &&
      (revision > 0 ? current?.mutation_digest === digest : current?.mutation_token === token),
  };
}

export const TABLE_VISITS = `CREATE TABLE IF NOT EXISTS visits(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts INTEGER NOT NULL,
      page TEXT NOT NULL DEFAULT '/',
      ref TEXT,
      ip TEXT,
      ua TEXT,
      w INTEGER,
      h INTEGER
    )`;

export const TABLE_SENSORS = `CREATE TABLE IF NOT EXISTS sensor_latest(
      board TEXT NOT NULL,
      channel TEXT NOT NULL,
      ts INTEGER NOT NULL,
      sensor TEXT NOT NULL,
      ok INTEGER NOT NULL,
      payload TEXT NOT NULL,
      PRIMARY KEY(board, channel)
    )`;

export const TABLE_HISTORY = `CREATE TABLE IF NOT EXISTS sensor_history(
      channel TEXT NOT NULL,
      bucket TEXT NOT NULL,
      n INTEGER NOT NULL,
      data TEXT NOT NULL,
      updated_ts INTEGER NOT NULL,
      PRIMARY KEY(channel, bucket)
    )`;

export const TABLE_ANCHORS = `CREATE TABLE IF NOT EXISTS anchors(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid TEXT UNIQUE NOT NULL,
        created_ts INTEGER NOT NULL,
        anchor_time TEXT NOT NULL,
        time_precision TEXT NOT NULL DEFAULT 'second',
        horizon TEXT NOT NULL DEFAULT 'now',
        project TEXT NOT NULL DEFAULT 'pending',
        title TEXT NOT NULL,
        content TEXT NOT NULL
      )`;

export const TABLE_ESSAYS = `CREATE TABLE IF NOT EXISTS essays(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid TEXT UNIQUE NOT NULL,
        created_ts INTEGER NOT NULL,
        updated_ts INTEGER NOT NULL,
        display_order INTEGER NOT NULL DEFAULT 100,
        title TEXT NOT NULL,
        content TEXT NOT NULL
      )`;

export const TABLE_OBSERVATIONS = `CREATE TABLE IF NOT EXISTS observations(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid TEXT UNIQUE NOT NULL,
        created_ts INTEGER NOT NULL,
        updated_ts INTEGER NOT NULL,
        title TEXT NOT NULL,
        category TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]',
        summary TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        discovered_at TEXT NOT NULL,
        source_name TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        published INTEGER NOT NULL DEFAULT 0
      )`;

export const TABLE_OBSERVATION_LINKS = `CREATE TABLE IF NOT EXISTS observation_links(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid TEXT UNIQUE NOT NULL,
        created_ts INTEGER NOT NULL,
        updated_ts INTEGER NOT NULL,
        source_uid TEXT NOT NULL,
        target_uid TEXT NOT NULL,
        relation TEXT NOT NULL,
        strength TEXT NOT NULL DEFAULT 'medium'
      )`;

export function ensureObservationLinksTable(env) {
  return runOnce(env, "observation_links:strength", async () => {
    await env.DB.prepare(TABLE_OBSERVATION_LINKS).run();
    const columns = await env.DB.prepare("PRAGMA table_info(observation_links)").all();
    if (!(columns.results || []).some((column) => column.name === "strength")) {
      try {
        await env.DB.prepare("ALTER TABLE observation_links ADD COLUMN strength TEXT NOT NULL DEFAULT 'medium'").run();
      } catch (error) {
        const latest = await env.DB.prepare("PRAGMA table_info(observation_links)").all();
        if (!(latest.results || []).some((column) => column.name === "strength")) throw error;
      }
    }
  });
}

export function ensureAnchorsTable(env) {
  return runOnce(env, "anchors:migration", () => ensureAnchorsTableOnce(env));
}

// 公开查询依赖 published 标志做纵深防御（写入侧本就只保留公开副本，
// 撤下即 DELETE）。存量行按同一不变量一次性回填为 1。
export function ensureObservationsTable(env) {
  return runOnce(env, "observations:migration", () => ensureObservationsTableOnce(env));
}

async function ensureObservationsTableOnce(env) {
  await env.DB.prepare(TABLE_OBSERVATIONS).run();
  if (!await hasColumn(env, "observations", "published")) {
    try {
      await env.DB.batch([
        env.DB.prepare("ALTER TABLE observations ADD COLUMN published INTEGER NOT NULL DEFAULT 0"),
        env.DB.prepare("UPDATE observations SET published = 1"),
      ]);
    } catch (error) {
      // Another isolate may have completed the entire migration.
      if (!await hasColumn(env, "observations", "published")) throw error;
    }
  }
}

async function ensureAnchorsTableOnce(env) {
  await env.DB.prepare(TABLE_ANCHORS).run();
  const columns = await env.DB.prepare("PRAGMA table_info(anchors)").all();
  const names = (columns.results || []).map((column) => column.name);
  if (!names.includes("horizon")) {
    await env.DB.prepare(
      "ALTER TABLE anchors ADD COLUMN horizon TEXT NOT NULL DEFAULT 'now'"
    ).run();
  }
  if (!names.includes("project")) {
    await env.DB.prepare(
      "ALTER TABLE anchors ADD COLUMN project TEXT NOT NULL DEFAULT 'pending'"
    ).run();
  }
  for (const column of ["badge", "badge_kind"]) {
    if (!names.includes(column)) {
      await env.DB.prepare(
        `ALTER TABLE anchors ADD COLUMN ${column} TEXT NOT NULL DEFAULT ''`
      ).run();
    }
  }
  return true;
}

export function ensureMemoriesTable(env) {
  return runOnce(env, "memories:migration", () => ensureMemoriesTableOnce(env));
}

/**
 * 结构迁移只随 isolate 冷启动执行一次；数据回填仅在其对应列刚被
 * ALTER 添加时执行；title 合并是一次性迁移（KV 标记），完成后不再全表扫描。
 */
async function ensureMemoriesTableOnce(env) {
  await env.DB.prepare(
    `CREATE TABLE IF NOT EXISTS memories(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      uid TEXT UNIQUE NOT NULL,
      created_ts INTEGER NOT NULL,
      memory_date TEXT NOT NULL,
      perspective TEXT NOT NULL,
      source TEXT NOT NULL,
      title TEXT NOT NULL,
      content TEXT NOT NULL,
      memory_time TEXT,
      time_precision TEXT NOT NULL DEFAULT 'second'
    )`
  ).run();
  const columns = await env.DB.prepare("PRAGMA table_info(memories)").all();
  const names = (columns.results || []).map((column) => column.name);
  if (!names.includes("memory_time")) {
    await env.DB.prepare("ALTER TABLE memories ADD COLUMN memory_time TEXT").run();
    await env.DB.prepare(
      `UPDATE memories
       SET memory_time = memory_date || 'T00:00:00+08:00'
       WHERE memory_time IS NULL OR memory_time = ''`
    ).run();
  }
  if (!names.includes("time_precision")) {
    await env.DB.prepare(
      "ALTER TABLE memories ADD COLUMN time_precision TEXT NOT NULL DEFAULT 'second'"
    ).run();
    await env.DB.prepare("UPDATE memories SET time_precision = 'date'").run();
  }
  const titleMerged = env.CONFIG ? await env.CONFIG.get("memories:title-merged") : null;
  if (titleMerged !== "1") {
    await env.DB.prepare(
      `UPDATE memories
       SET content = CASE
             WHEN trim(title) NOT IN ('', '.')
             THEN trim(title) || CASE WHEN trim(content) != '' THEN char(10) || content ELSE '' END
             ELSE content
           END,
           title = ''
       WHERE title IS NOT NULL AND title != ''`
    ).run();
    if (env.CONFIG) await env.CONFIG.put("memories:title-merged", "1");
  }
  return true;
}
