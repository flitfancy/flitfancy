"""flitfancy 控制台服务（基础功能使用 Python 标准库，NAS 桥按需加载 SMB 依赖）。

运行（在 backend 目录下）：
    python server.py
然后打开 http://localhost:2671/

职责：
- 提供前端静态站点（../docs：首页/项目/日志/控制台，docs 即 GitHub Pages 发布目录）
- 接收感知板 STREAM/WiFi 数据（POST /api/ingest，支持 CSV 行或 JSON）
- 保存传感器读数与记忆（SQLite: data/flitfancy.db）
- 给控制台和小流萤的大脑（AstrBot）提供查询 API
"""

import getpass
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

from flitfancy_auth import AdminAuth, MIN_NEW_PASSWORD_LENGTH
from flitfancy_launcher import LauncherService
from flitfancy_audio import AudioService
from flitfancy_sensor_device import SensorDeviceService
from flitfancy_bridge import BridgeService
from flitfancy_activity import ActivityService
from flitfancy_core import (
    CST,
    LocalConfigError,
    base_url_for_model,
    cfg_bool,
    normalize_protocol_name,
    normalize_reflections,
    now_iso,
)
from flitfancy_http import HttpDependencies, create_handler
from flitfancy_flitime import FlitimeService
from flitfancy_model_history import ModelHistoryService
from flitfancy_openai import ask_openai, configured_settings
from flitfancy_consultations import ConsultationStore
from flitfancy_collectors import CollectorService
from flitfancy_observations import ObservationService, decode_tags
from flitfancy_essays import EssayService
from flitfancy_resources import ResourceService
from flitfancy_tianxin import TianxinTurns
from flitfancy_sensors import (
    SENSOR_CSV_FIELDS,
    public_environment_rows,
    normalize_sensor_row,
    parse_sensor_csv_line,
    sensor_row_public,
)
from flitfancy_storage import SQLiteStore
from flitfancy_sync import (
    LatestSensorSyncQueue, PublicContentSyncQueue, WORKER_REQUEST_BYTES,
    WorkerClient, encode_worker_payload,
)


def _env_int(name, default, minimum=0):
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(minimum, value)


BASE = os.path.dirname(os.path.abspath(__file__))
SITE_ROOT = os.path.normpath(os.path.join(BASE, "..", "docs"))
DB_PATH = os.environ.get("FLITFANCY_DB_PATH") or os.path.join(BASE, "data", "flitfancy.db")
SENSOR_RAW_DATA_DIR = os.environ.get("FLITFANCY_SENSOR_RAW_DATA_DIR") or os.path.normpath(os.path.join(BASE, "..", "data", "sensors"))
# 默认只监听回环：LAN 侧入口只有监听器（7777，供感知板推送），
# 后端 2671 供 cloudflared 隧道与本地浏览器使用，无需暴露局域网。
HOST = os.environ.get("FLITFANCY_HOST") or "127.0.0.1"
PORT = int(os.environ.get("FLITFANCY_PORT") or "2671")
SENSOR_RETENTION_DAYS = _env_int("FLITFANCY_SENSOR_RETENTION_DAYS", 14, 1)
SENSOR_PRUNE_INTERVAL_SECONDS = _env_int(
    "FLITFANCY_SENSOR_PRUNE_INTERVAL_SECONDS", 3600, 0,
)

AI_CONFIG_PATH = os.environ.get("FLITFANCY_AI_CONFIG_PATH") or os.path.join(BASE, "ai_local.json")

# 直连 AI 服务，不走系统/环境代理（本机 git 代理是给 GitHub 用的）
AI_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

REQUEST_READ_TIMEOUT = 10            # slowloris 防护：请求头/体读取阶段最长等待秒数
_config_lock = threading.RLock()

_store = SQLiteStore(
    DB_PATH,
    sensor_retention_days=SENSOR_RETENTION_DAYS,
    prune_interval_seconds=SENSOR_PRUNE_INTERVAL_SECONDS,
)

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}


def compute_history_buckets(hours, channel=None):
    return _store.compute_history_buckets(hours, channel)


def sync_public_history(hours=26):
    """把最近 N 小时的分桶历史幂等同步到 Worker（历史上云）。
    返回 (是否成功, 提示)。失败不影响本地。"""
    rows = [
        {key: None if isinstance(value, float) and not math.isfinite(value) else value
         for key, value in row.items()}
        for row in public_environment_rows(compute_history_buckets(hours))
        # Ignore malformed legacy channels so they cannot block valid history.
        if re.fullmatch(r"CH[0-9]+", row.get("channel") or "")
    ]
    if not rows:
        return True, "暂无数据"
    envelope_size = len(encode_worker_payload({"rows": []}))
    batch = []
    batch_size = envelope_size
    for row in rows:
        row_size = len(encode_worker_payload(row))
        if row_size + envelope_size > WORKER_REQUEST_BYTES:
            return False, "单条公网传感器历史超过接口上限"
        separator = 2 if batch else 0  # json.dumps separates rows with ", ".
        if len(batch) >= 40 or batch_size + row_size + separator > WORKER_REQUEST_BYTES:
            ok, note = worker_post("/admin/sensors-history", {"rows": batch}, 15, "公网历史接口")
            if not ok:
                return ok, note
            batch = []
            batch_size = envelope_size
            separator = 0
        batch.append(row)
        batch_size += row_size + separator
    return worker_post("/admin/sensors-history", {"rows": batch}, 15, "公网历史接口")


def _history_sync_loop():
    """每 5 分钟把分桶历史同步到 Worker；断网只记日志不重试风暴。"""
    time.sleep(15)   # 启动后先同步一次
    while True:
        _run_public_sync_round()
        time.sleep(300)


def _run_public_sync_round():
    jobs = (
        ("传感器历史", sync_public_history),
        ("锚点", sync_pending_anchors),
        ("日记", sync_pending_memories),
        ("短文", sync_pending_essays),
        ("见闻", sync_pending_observations),
        ("星弦", sync_pending_observation_links),
        ("内容配置", sync_pending_public_config),
    )
    for name, sync in jobs:
        try:
            status, note = sync()
        except Exception:
            # Treat a failed job as pending and continue through the other queues.
            print("[%s] 公网%s同步中断，下轮重试" % (now_iso(), name))
        else:
            if status is False or (type(status) is int and note):
                print("[%s] 公网%s同步暂未完成: %s" % (now_iso(), name, note))


MEMORIES_SELECT = (
    "uid, memory_time AS time, time_precision AS precision, "
    "perspective, content, synced"
)

_service_cache_lock = threading.Lock()
_service_cache = {"t": 0.0, "listener": False, "audio": False, "tunnel": False}

_status_counts_cache = {"t": 0.0, "sensors": 0, "notes": 0}
_status_counts_lock = threading.Lock()


def _status_counts():
    """传感器/笔记计数，缓存 10 秒——/api/status 每几秒被轮询，
    每次 COUNT(*) 全表扫没有意义。"""
    now = time.monotonic()
    with _status_counts_lock:
        if now - _status_counts_cache["t"] < 10:
            return _status_counts_cache["sensors"], _status_counts_cache["notes"]
    con = db()
    n_sensors = con.execute("SELECT COUNT(*) FROM sensors").fetchone()[0]
    n_notes = con.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
    con.close()
    with _status_counts_lock:
        _status_counts_cache.update({"t": now, "sensors": n_sensors, "notes": n_notes})
    return n_sensors, n_notes


def service_status():
    """轻量心跳：感知板监听器、音频服务与隧道进程；
    结果缓存 3 秒。"""
    now = time.monotonic()
    with _service_cache_lock:
        if now - _service_cache["t"] < 3:
            return {
                "listener": _service_cache["listener"],
                "audio": _service_cache["audio"],
                "tunnel": _service_cache["tunnel"],
            }
    # 注意：绝不能主动连 7777 探测——监听器把任何新 TCP 连接都当作
    # “新板接入”并切换会话，探测会反复打断真实板端的数据流。
    # 只以“最近 30 秒内有新鲜快照”作为监听器健康的依据。
    listener = False
    con = db()
    last_ts = con.execute(
        "SELECT MAX(ts) FROM sensors WHERE channel IS NOT NULL"
    ).fetchone()[0]
    con.close()
    if last_ts:
        try:
            parsed = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=CST)
            age = (datetime.now(CST) - parsed.astimezone(CST)).total_seconds()
            listener = 0 <= age <= 30
        except ValueError:
            listener = False
    audio = False
    try:
        with socket.create_connection(("127.0.0.1", 7865), timeout=0.2):
            audio = True
    except OSError:
        pass
    tunnel = False
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq cloudflared.exe", "/NH"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        tunnel = "cloudflared" in out
    except Exception:
        pass
    with _service_cache_lock:
        _service_cache.update({
            "t": now, "listener": listener, "audio": audio, "tunnel": tunnel,
        })
    return {"listener": listener, "audio": audio, "tunnel": tunnel}


def db():
    return _store.connect()


def db_init():
    _store.initialize()


def prune_sensor_history():
    return _store.prune_sensor_history()


def maybe_prune_sensor_history(force=False):
    return _store.maybe_prune(force=force)


_protocol_name_cache = {"t": 0.0, "name": ""}


def protocol_name():
    r"""读取安装脚本注册的随机协议名（HKCU\Software\FlitFancy\ProtocolName）。
    60 秒缓存；非法或未安装时返回空串，让前端保持服务按钮禁用。"""
    now = time.monotonic()
    if _protocol_name_cache["t"] and now - _protocol_name_cache["t"] < 60:
        return _protocol_name_cache["name"]
    name = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\FlitFancy") as key:
            value, _ = winreg.QueryValueEx(key, "ProtocolName")
            name = normalize_protocol_name(value)
    except Exception:
        name = ""
    _protocol_name_cache["t"] = now
    _protocol_name_cache["name"] = name
    return name


_local_cfg_cache = {"path": "", "mtime": 0.0, "data": {}}


def _read_local_cfg(*, for_write=False):
    """Reads may fall back to defaults. A write must read an existing file successfully."""
    try:
        if not for_write:
            mtime = os.path.getmtime(AI_CONFIG_PATH)
            if (_local_cfg_cache["path"] == AI_CONFIG_PATH
                    and _local_cfg_cache["mtime"] == mtime):
                return _local_cfg_cache["data"]
        with open(AI_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("local configuration must be a JSON object")
        if not for_write:
            _local_cfg_cache.update({"path": AI_CONFIG_PATH, "mtime": mtime, "data": data})
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if for_write:
            raise LocalConfigError("现有配置读取失败，已保留原文件") from None
        return {}


def ai_config():
    """读取 AI 服务配置：环境变量优先，回退到本地 ai_local.json。"""
    cfg = _read_local_cfg()
    return {
        "base_url": (
            os.environ.get("FLITFANCY_AI_BASE_URL")
            or cfg.get("base_url")
            or "https://api.deepseek.com"
        ).rstrip("/"),
        "api_key": os.environ.get("FLITFANCY_AI_KEY") or cfg.get("api_key") or "",
        "model": os.environ.get("FLITFANCY_AI_MODEL") or cfg.get("model") or "deepseek-chat",
        "system": (
            os.environ.get("FLITFANCY_AI_SYSTEM") or cfg.get("system") or ""
        ).strip(),
    }


def ai_config_save(updates):
    """Merge updates, or derive them from the latest configuration under the same lock."""
    with _config_lock:
        cfg = _read_local_cfg(for_write=True)
        if callable(updates):
            updates = updates(cfg)
        # Save the content and its retry marker together.
        PublicContentSyncQueue.record_changes(cfg, updates, time.time_ns() // 1000)
        cfg.update(updates)
        tmp_path = None
        try:
            parent = os.path.dirname(os.path.abspath(AI_CONFIG_PATH))
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent,
                                             prefix=".flitfancy-config-", delete=False) as f:
                tmp_path = f.name
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, AI_CONFIG_PATH)
            _local_cfg_cache.update({"path": "", "mtime": 0.0, "data": {}})
        except OSError:
            raise LocalConfigError("配置保存失败，已保留原文件") from None
        finally:
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return cfg


_admin_auth = AdminAuth(
    read_config=_read_local_cfg,
    save_config=ai_config_save,
    config_lock=_config_lock,
)
# 仅供既有诊断/冒烟测试观察失败锁定状态；认证实现由 AdminAuth 单点维护。
_admin_fails = _admin_auth.failures


_worker_client = WorkerClient(_read_local_cfg, AI_OPENER)


def worker_post(endpoint, payload, timeout=8, error_label="公网接口"):
    return _worker_client.post(endpoint, payload, timeout, error_label)


def sync_public_config(updates):
    """访问开关沿用原接口；公开内容采用可持久重试的版本同步。"""
    results = []
    if "chat_enabled" in updates:
        results.append(worker_post("/admin/toggle", {"chat_enabled": updates["chat_enabled"]}, 8, "公网配置接口"))
    content_keys = [key for key in PublicContentSyncQueue.KEYS if key in updates]
    if content_keys:
        try:
            results.append(_public_content_sync.flush(content_keys))
        except LocalConfigError:
            results.append((False, "本机配置暂不可用，已保留待同步记录"))
    return all(ok for ok, _ in results), next((note for ok, note in results if not ok), "")


_public_content_sync = PublicContentSyncQueue(
    lambda: _read_local_cfg(for_write=True), ai_config_save, _config_lock, worker_post,
)


def sync_pending_public_config():
    return _public_content_sync.flush()

def sync_public_memory(memory):
    """把一条本地日记幂等同步到 Worker。返回 (是否成功, 提示)。"""
    payload = {
        "uid": memory["uid"],
        "sync_revision": memory.get("sync_revision", 1),
        "created_at": memory["created_at"],
        "time": memory["memory_time"],
        "precision": memory["time_precision"],
        "perspective": memory["perspective"],
        "source": memory["source"],
        "content": memory["content"],
    }
    return worker_post("/admin/memories", payload, 8, "公网日记接口")


def sync_public_anchor(anchor):
    """把一条本地锚点幂等同步到 Worker。返回 (是否成功, 提示)。"""
    payload = {
        "uid": anchor["uid"],
        "sync_revision": anchor.get("sync_revision", 1),
        "created_at": anchor["created_at"],
        "time": anchor["anchor_time"],
        "precision": anchor["time_precision"],
        "horizon": anchor["horizon"],
        "project": anchor["project"],
        "title": anchor["title"],
        "content": anchor["content"],
        "badge": anchor.get("badge", ""),
        "badge_kind": anchor.get("badge_kind", ""),
    }
    if anchor["time_precision"] == "none":
        # 旧 Worker 会忽略卡片状态；明确确认后才清除待同步标记。
        return _worker_client.post(
            "/admin/anchors", payload, 8, "公网锚点接口",
            expected_response={"precision": "none", "badge": payload["badge"], "badge_kind": payload["badge_kind"]},
        )
    return worker_post("/admin/anchors", payload, 8, "公网锚点接口")


def sync_public_essay(essay):
    """公开短文同步内容；草稿和归档只发送撤下指令，不上传正文。"""
    published = essay["status"] == "public"
    payload = {
        "uid": essay["uid"],
        "sync_revision": essay.get("sync_revision", 1),
        "published": published,
    }
    if published:
        payload.update({
            "created_at": essay["created_at"],
            "updated_at": essay["updated_at"],
            "title": essay["title"],
            "content": essay["content"],
            "display_order": essay["display_order"],
        })
    return worker_post("/admin/essays", payload, 8, "公网短文接口")


def sync_public_observation(observation):
    """只把公开星球同步到 Worker；草稿和归档发送撤下指令。"""
    published = observation["status"] == "public"
    payload = {"uid": observation["uid"], "published": published,
               "sync_revision": observation.get("sync_revision", 1)}
    if published:
        payload.update({
            "created_at": observation["created_at"],
            "updated_at": observation["updated_at"],
            "title": observation["title"],
            "category": observation["category"],
            "tags": decode_tags(observation["tags_json"]),
            "summary": observation["summary"],
            "content": observation["content"],
            "discovered_at": observation["discovered_at"],
            "source_name": observation["source_name"],
            "source_url": observation["source_url"],
        })
    return worker_post("/admin/observations", payload, 8, "公网见闻接口")


def sync_public_observation_link(link):
    """只有弦的两端均公开时才在 Worker 保留公开副本。"""
    if "sync_published" in link:
        # Pending rows capture endpoint visibility and link revision in one DB read.
        published = bool(link["sync_published"])
    else:
        con = db()
        try:
            statuses = con.execute(
                "SELECT uid, status FROM observations WHERE uid IN (?, ?)",
                (link["source_uid"], link["target_uid"]),
            ).fetchall()
        finally:
            con.close()
        published = len(statuses) == 2 and all(row["status"] == "public" for row in statuses)
    payload = {"uid": link["uid"], "published": published,
               "sync_revision": link.get("sync_revision", 1)}
    if published:
        payload.update({
            "created_at": link["created_at"],
            "updated_at": link["updated_at"],
            "source_uid": link["source_uid"],
            "target_uid": link["target_uid"],
            "relation": link["relation"],
            "strength": link.get("strength", "medium"),
        })
    # 旧 Worker 会忽略 strength；只有明确确认后才能清除本地待同步标记。
    return _worker_client.post(
        "/admin/observation-links", payload, 8, "公网星弦接口",
        expected_response={"strength": payload["strength"]} if published else None,
    )


def _sync_pending_rows(table, pusher, limit):
    """重试补传 synced=0 的滞留记录（锚点/日记/短文/见闻共用）：
    逐条推送，失败即停（不重试风暴），成功后仅确认发出的版本。"""
    rows = _store.pending_rows(table, limit)
    synced = 0
    note = ""
    for row in rows:
        ok, note = pusher(row)
        if not ok:
            break
        if _store.mark_synced(table, row["uid"], row["sync_revision"]):
            synced += 1
        else:
            note = "内容已更新，本次旧版本回执已忽略"
    return synced, note


def sync_pending_anchors(limit=20):
    """重试未同步的本地锚点。"""
    return _sync_pending_rows("anchors", sync_public_anchor, limit)


def sync_pending_memories(limit=20):
    """重试未同步的本地日记，避免临时断网造成记录丢失。"""
    return _sync_pending_rows("memories", sync_public_memory, limit)


def sync_pending_essays(limit=20):
    """同步公开短文或撤下已转为草稿/归档的公网副本。"""
    return _sync_pending_rows("essays", sync_public_essay, limit)


def sync_pending_observations(limit=20):
    """同步公开星球或撤下草稿、归档的公网副本。"""
    return _sync_pending_rows("observations", sync_public_observation, limit)


def sync_pending_observation_links(limit=40):
    """同步两端均公开的弦，其他弦只发送撤下指令。"""
    return _sync_pending_rows("observation_links", sync_public_observation_link, limit)


def sync_public_sensors(rows):
    """把一批最新传感器快照同步到 Worker。网络失败不影响本地采集。"""
    if not rows:
        return False
    ok, _ = worker_post("/admin/sensors", {"rows": rows}, 8, "公网传感器接口")
    return ok

def queue_public_sensor_sync(rows):
    _sensor_sync_queue.enqueue(rows)


_sensor_sync_queue = LatestSensorSyncQueue(
    ready=_worker_client.ready,
    sender=sync_public_sensors,
)


def _set_admin_password(username, password, create=False):
    return _admin_auth.set_password(username, password, create=create)


def admin_login(ip, username, password):
    return _admin_auth.login(ip, username, password)


def admin_token_valid(token, ip):
    return _admin_auth.token_valid(token, ip)


def admin_logout(token):
    _admin_auth.logout(token)


def ingest_json(row, board=None, con=None):
    """把一行 JSON 传感器数据写入 sensors 表并返回规范化结果。
    con 传入时由调用方统一提交（批量 ingest 一次事务）。"""
    normalized = normalize_sensor_row(row, board=board)
    if not normalized["channel"] or not normalized["sensor"]:
        return None
    own = con is None
    if own:
        con = db()
    # The desktop listener and mobile relay can see the same board frame.
    # Match the physical frame and a narrow sampling-time window, rather than
    # treating each transport's receipt as a new measurement.
    if normalized["uptime_ms"] is not None and normalized["cycle"] is not None:
        frame_time = datetime.fromisoformat(normalized["ts"].replace("Z", "+00:00")).timestamp()
        candidates = con.execute(
            """SELECT * FROM sensors WHERE board=? AND channel=? AND uptime_ms=? AND cycle=?
               AND julianday(ts) BETWEEN julianday(?,'unixepoch') AND julianday(?,'unixepoch')
               ORDER BY id DESC LIMIT 4""",
            (normalized["board"], normalized["channel"], normalized["uptime_ms"], normalized["cycle"], frame_time - 2, frame_time + 2),
        ).fetchall()
        public = sensor_row_public(normalized)
        for candidate in candidates:
            previous = sensor_row_public(dict(candidate))
            if all(previous.get(field) == public.get(field) for field in SENSOR_CSV_FIELDS if field != "channel_index"):
                if all(public.get(key) for key in ("collector_id", "collector_name", "collector_type")):
                    extra = json.loads(candidate["extra"] or "{}")
                    extra.update({key: public[key] for key in ("collector_id", "collector_name", "collector_type")})
                    con.execute("UPDATE sensors SET extra=? WHERE id=?", (json.dumps(extra, ensure_ascii=False), candidate["id"]))
                    previous.update({key: public[key] for key in ("collector_id", "collector_name", "collector_type")})
                if own:
                    con.commit(); con.close()
                return previous
    con.execute(
        """INSERT INTO sensors(
            ts, board, uptime_ms, cycle, channel, sensor, ok,
            temp_c, rh_pct, pressure_pa,
            als_raw, uv_raw, voc_index, nox_index, co2_ppm, extra)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            normalized["ts"], normalized["board"], normalized["uptime_ms"],
            normalized["cycle"], normalized["channel"], normalized["sensor"],
            normalized["ok"], normalized["temp_c"], normalized["rh_pct"],
            normalized["pressure_pa"], normalized["als_raw"],
            normalized["uv_raw"], normalized["voc_index"],
            normalized["nox_index"], normalized["co2_ppm"],
            json.dumps(normalized["extra"], ensure_ascii=False),
        ),
    )
    if own:
        con.commit()
        con.close()
        maybe_prune_sensor_history()
    return sensor_row_public(normalized)


def ingest_csv_line(line, board=None, con=None):
    """解析固件原始 CSV 或 PC 监听器加过时间戳的 CSV 行。"""
    row = parse_sensor_csv_line(line)
    if row is None:
        return None
    return ingest_json(row, board=board, con=con)


_essay_service = EssayService(
    db, now_iso, _read_local_cfg, ai_config_save, sync_pending_essays, sync_public_config,
)

_observation_service = ObservationService(
    db, now_iso, sync_pending_observations, sync_pending_observation_links,
)

_resource_service = ResourceService(SITE_ROOT, now_iso)
_audio_service = AudioService()
_activity_service = ActivityService(
    DB_PATH,
    source_url=os.environ.get('FLITFANCY_ACTIVITYWATCH_URL', 'http://127.0.0.1:5600'),
    enabled=os.environ.get('FLITFANCY_ACTIVITYWATCH_ENABLED', '1').lower() not in ('0', 'false', 'no'),
)

_flitime_service = FlitimeService(_read_local_cfg, ai_config_save,
                                  os.path.join(os.path.dirname(DB_PATH), "flitime", "oracle.sqlite3"))
Handler = create_handler(HttpDependencies(
    tianxin_turns=TianxinTurns(os.environ.get("FLITFANCY_TIANXIN_DB_PATH") or (
        Path.home() / ".astrbot" / "data" / "plugin_data" / "astrbot_plugin_firefly_persona" / "core.sqlite3"
    )),
    consultation_service=ConsultationStore(),
    model_history_service=ModelHistoryService(db, _read_local_cfg, ask_openai,
        read_gateway=configured_settings),
    collector_service=CollectorService(db, ingest_json, os.path.join(SENSOR_RAW_DATA_DIR, "collectors")),
    sensor_device_service=SensorDeviceService(),
    flitime_service=_flitime_service,
    audio_service=_audio_service,
    activity_service=_activity_service,
    launcher_service=LauncherService(os.path.join(os.path.dirname(DB_PATH), "launcher")),
    bridge_service=BridgeService(_read_local_cfg, ai_config_save,
                                 os.path.join(os.path.dirname(DB_PATH), "bridge")),
    ai_opener=AI_OPENER,
    cst=CST,
    memories_select=MEMORIES_SELECT,
    mime=MIME,
    sensor_retention_days=SENSOR_RETENTION_DAYS,
    site_root=SITE_ROOT,
    read_local_config=_read_local_cfg,
    status_counts=_status_counts,
    worker_client=_worker_client,
    admin_login=admin_login,
    admin_logout=admin_logout,
    admin_token_valid=admin_token_valid,
    ai_config=ai_config,
    ai_config_save=ai_config_save,
    base_url_for_model=base_url_for_model,
    cfg_bool=cfg_bool,
    compute_history_buckets=compute_history_buckets,
    db=db,
    ingest_csv_line=ingest_csv_line,
    ingest_json=ingest_json,
    maybe_prune_sensor_history=maybe_prune_sensor_history,
    normalize_reflections=normalize_reflections,
    observation_service=_observation_service,
    essay_service=_essay_service,
    now_iso=now_iso,
    protocol_name=protocol_name,
    queue_public_sensor_sync=queue_public_sensor_sync,
    resource_service=_resource_service,
    sensor_row_public=sensor_row_public,
    service_status=service_status,
    sync_pending_anchors=sync_pending_anchors,
    sync_pending_memories=sync_pending_memories,
    sync_public_config=sync_public_config,
))
class FlitFancyServer(ThreadingHTTPServer):
    """带并发上限的线程服务器：超出 32 个活动连接时直接断开新连接，
    防止 slowloris/连接风暴耗尽线程与句柄。"""
    daemon_threads = True
    # HTTP/2/3 gateways fan a page's parallel assets into new HTTP/1 connections.
    # The stdlib backlog of 5 rejects these bursts before worker slots are used.
    request_queue_size = 128
    # Windows SO_REUSEADDR allows two live backends to answer the same port.
    # Exclusive binding makes a duplicate launch fail instead of serving old code.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    _slots = threading.BoundedSemaphore(32)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            request.close()
            return
        # slowloris 防护：槽位只限并发数，这里再给连接设读超时——
        # 覆盖头阶段（读请求行/请求头）与体阶段（rfile.read），
        # 拖慢速读的连接到点即断，不占线程。
        try:
            request.settimeout(REQUEST_READ_TIMEOUT)
        except OSError:
            pass
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main():
    if "--set-password" in sys.argv:
        i = sys.argv.index("--set-password")
        username = None
        new_pwd = None
        if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("-"):
            username = sys.argv[i + 1]
        if i + 2 < len(sys.argv) and not sys.argv[i + 2].startswith("-"):
            new_pwd = sys.argv[i + 2]
        if not username:
            print("用法：python server.py --set-password <用户名> [新密码]")
            sys.exit(1)
        if not new_pwd:
            new_pwd = getpass.getpass("请输入 %s 的新密码: " % username).strip()
        if len(new_pwd) < MIN_NEW_PASSWORD_LENGTH:
            print("新密码至少 %d 位，未修改" % MIN_NEW_PASSWORD_LENGTH)
            sys.exit(1)
        _set_admin_password(username, new_pwd, create=True)
        print("账号 %s 的密码已更新（本地只存哈希，不存明文）" % username)
        return
    db_init()
    threading.Thread(
        target=_history_sync_loop, name="history-public-sync", daemon=True
    ).start()
    server = FlitFancyServer((HOST, PORT), Handler)
    weather_stop = threading.Event()
    threading.Thread(target=_flitime_service.run_weather_sync, args=(weather_stop,),
                     name="flitime-weather-sync", daemon=True).start()
    _activity_service.start()
    print("flitfancy 控制台服务已启动: http://localhost:%d/" % PORT)
    print("前端目录: %s" % SITE_ROOT)
    print("数据文件: %s" % DB_PATH)
    print("SQLite 感知明细保留: 最近 %d 天" % SENSOR_RETENTION_DAYS)
    print("原始感知数据永久目录: %s" % SENSOR_RAW_DATA_DIR)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        weather_stop.set()
        _activity_service.close()
        server.server_close()


if __name__ == "__main__":
    main()
