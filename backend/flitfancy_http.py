"""FlitFancy HTTP 路由与请求边界；领域能力通过显式依赖注入。"""

import ipaddress
import json
import os
import re
import secrets
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler
from flitfancy_core import LocalConfigError
from flitfancy_launcher import LauncherError
from flitfancy_bridge import BridgeError, LAN_NETWORKS, UPLOAD_WINDOW
from flitfancy_activity import ActivityError
from flitfancy_refresh import RefreshRegistry
from flitfancy_collectors import CollectorError
from flitfancy_flitime import FlitimeError
from flitfancy_storage import latest_sensor_rows
from flitfancy_openai import OpenAIError, ask_openai, bootstrap_secret_manager, public_status, save_gateway_config, model_catalog, model_usage
from flitfancy_model_history import ModelHistoryError
from flitfancy_web_attachments import WebDialogueAttachments

# Every API requires an administrator unless its exact method/path is listed
# here. These exceptions apply only to verified loopback clients and Hosts;
# remote console requests retain their existing administrator boundary.
LOCAL_ANONYMOUS_ROUTES = frozenset({
    ('GET', '/api/status'), ('GET', '/api/resources'),
    ('GET', '/api/sensors/latest'), ('GET', '/api/sensors/history'),
    ('GET', '/api/memories'), ('GET', '/api/anchors'),
    ('GET', '/api/essays'), ('GET', '/api/essays/featured'),
    ('GET', '/api/observations'), ('GET', '/api/reflections'),
    ('POST', '/api/ingest'),
})

@dataclass(frozen=True)
class HttpDependencies:
    audio_service: object
    activity_service: object
    launcher_service: object
    bridge_service: object
    ai_opener: object
    cst: object
    memories_select: str
    mime: dict
    sensor_retention_days: int
    site_root: str
    read_local_config: object
    status_counts: object
    worker_client: object
    admin_login: object
    admin_logout: object
    admin_token_valid: object
    ai_config: object
    ai_config_save: object
    base_url_for_model: object
    cfg_bool: object
    compute_history_buckets: object
    db: object
    ingest_csv_line: object
    ingest_json: object
    maybe_prune_sensor_history: object
    normalize_reflections: object
    observation_service: object
    essay_service: object
    now_iso: object
    protocol_name: object
    queue_public_sensor_sync: object
    resource_service: object
    sensor_row_public: object
    service_status: object
    sync_pending_anchors: object
    sync_pending_memories: object
    sync_public_config: object
    sensor_device_service: object = None
    collector_service: object = None
    consultation_service: object = None
    model_history_service: object = None
    flitime_service: object = None
    tianxin_turns: object = None


def create_handler(app):
    """创建只可访问已声明领域能力的请求处理器。"""
    audio_service = app.audio_service
    sensor_device_service = app.sensor_device_service
    flitime_service = app.flitime_service
    collector_service = app.collector_service
    consultation_service = app.consultation_service
    model_history_service = app.model_history_service
    activity_service = app.activity_service
    launcher_service = app.launcher_service
    bridge_service = app.bridge_service
    AI_OPENER = app.ai_opener
    CST = app.cst
    MEMORIES_SELECT = app.memories_select
    MIME = app.mime
    SENSOR_RETENTION_DAYS = app.sensor_retention_days
    SITE_ROOT = app.site_root
    _read_local_cfg = app.read_local_config
    _status_counts = app.status_counts
    _worker_client = app.worker_client
    admin_login = app.admin_login
    admin_logout = app.admin_logout
    admin_token_valid = app.admin_token_valid
    ai_config = app.ai_config
    ai_config_save = app.ai_config_save
    base_url_for_model = app.base_url_for_model
    cfg_bool = app.cfg_bool
    compute_history_buckets = app.compute_history_buckets
    db = app.db
    ingest_csv_line = app.ingest_csv_line
    ingest_json = app.ingest_json
    maybe_prune_sensor_history = app.maybe_prune_sensor_history
    normalize_reflections = app.normalize_reflections
    observation_service = app.observation_service
    essay_service = app.essay_service
    now_iso = app.now_iso
    protocol_name = app.protocol_name
    queue_public_sensor_sync = app.queue_public_sensor_sync
    resource_service = app.resource_service
    sensor_row_public = app.sensor_row_public
    service_status = app.service_status
    sync_pending_anchors = app.sync_pending_anchors
    sync_pending_memories = app.sync_pending_memories
    sync_public_config = app.sync_public_config
    refresh_registry = RefreshRegistry()

    class Handler(BaseHTTPRequestHandler):
        server_version = "flitfancy/1.0"

        def send_response(self, code, message=None):
            if getattr(self, '_refresh_ticket', None) is not None:
                self._refresh_status = code
            super().send_response(code, message)

        def log_message(self, fmt, *args):
            if urllib.parse.urlparse(self.path).path.startswith(("/api/bridge/", "/api/collectors")):
                # Private filenames and task query strings must not enter logs.
                private_path = urllib.parse.urlparse(self.path).path
                fmt, args = ("collector %s" if private_path.startswith('/api/collectors') else "bridge %s"), (private_path,)
            print("[%s] %s" % (now_iso(), fmt % args))

        def _send(self, code, body, content_type="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False)
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            if urllib.parse.urlparse(self.path).path.startswith("/api/"):
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                # 客户端在响应途中断开（刷新/关标签页/轮询超时）：
                # 静默收尾，绝不让单次断连异常冒泡为整个服务退出。
                pass

        def _read_body(self, limit=1_000_000):
            raw = self.headers.get("Content-Length")
            try:
                length = int(raw) if raw is not None else 0
            except ValueError:
                return None
            if length <= 0 or length > limit:
                return None
            return self.rfile.read(length)

        def _json_body(self, limit=1_000_000):
            """读取并解析 JSON 请求体；失败时已发送 400 并返回 None。"""
            body = self._read_body(limit=limit)
            if not body:
                self._send(400, {"error": "empty body"})
                return None
            try:
                data = json.loads(body.decode("utf-8"))
            except ValueError:
                self._send(400, {"error": "bad json"})
                return None
            if not isinstance(data, dict):
                self._send(400, {"error": "bad json"})
                return None
            return data

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/"):
                if not self._api_guard('GET', path):
                    return
                # Observe existing reads after authorization, not their bodies
                # or query strings. Uploads, exports and this ledger are absent
                # from the fixed catalog and retain their direct dispatch.
                ticket = refresh_registry.begin(path)
                if ticket is None:
                    self._api_get(path, parsed.query)
                    return
                self._refresh_ticket = ticket
                self._refresh_status = None
                completed = False
                try:
                    self._api_get(path, parsed.query)
                    completed = True
                finally:
                    refresh_registry.finish(ticket, self._refresh_status, failed=not completed)
                    self._refresh_ticket = None
                return
            self._serve_static(path)

        def do_POST(self):
            # 读超时：声明 Content-Length 后挂起不发的连接在 10 秒内被断开
            try:
                self.connection.settimeout(10)
            except OSError:
                pass
            parsed = urllib.parse.urlparse(self.path)
            # CSRF 防线一：现代浏览器的跨站请求必带 Sec-Fetch-Site: cross-site
            # （含 text/plain 简单请求），一律拒绝。
            # CSRF 防线二（旧浏览器兜底）：不发 Sec-Fetch-Site 但发 Origin 的请求，
            # Origin 必须与控制台同源，否则拒绝。感知板/监听脚本/curl 等非浏览器
            # 客户端两个头都没有，不受影响。
            sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").lower()
            origin = (self.headers.get("Origin") or "").strip()
            if sec_fetch == "cross-site":
                self._send(403, {"ok": False, "error": "跨站请求被拒绝"})
                return
            if not sec_fetch and origin:
                host = (self.headers.get("Host") or "").strip()
                allowed_origins = {
                    "http://" + host,
                    "https://" + host,
                    "https://console.flitfancy.com",
                }
                if origin not in allowed_origins:
                    self._send(403, {"ok": False, "error": "跨站请求被拒绝"})
                    return
            if not self._api_guard('POST', parsed.path):
                return
            try:
                self._api_post(parsed)
            except LocalConfigError as exc:
                self._send(503, {"ok": False, "error": str(exc)})

        def _api_post(self, parsed):
            if parsed.path in ("/api/workbench/ascrn", "/api/workbench/ascrn/releases"):
                self._api_workbench_ascrn("POST", parsed.path.endswith("/releases"))
            elif parsed.path.startswith("/api/collectors/"):
                self._api_collectors_post(parsed.path)
            elif parsed.path.startswith("/api/flitime/"):
                self._api_flitime(parsed.path, parsed.query, "POST")
            elif parsed.path.startswith("/api/bridge/"):
                self._api_bridge_post(parsed.path, parsed.query)
            elif parsed.path.startswith("/api/launcher/"):
                self._api_launcher_post(parsed.path)
            elif parsed.path == "/api/ingest":
                self._api_ingest()
            elif parsed.path == "/api/command":
                self._api_command()
            elif parsed.path == "/api/notes":
                self._api_note_create()
            elif parsed.path == "/api/memories":
                self._api_memory_create()
            elif parsed.path == "/api/anchors":
                self._api_anchor_create()
            elif parsed.path == "/api/essays/featured":
                self._api_essay_feature()
            elif parsed.path == "/api/essays":
                self._api_essay_create()
            elif parsed.path == "/api/observations":
                self._api_observation_create()
            elif parsed.path == "/api/observation-links":
                self._api_observation_link_create()
            elif parsed.path == "/api/reflections":
                self._api_reflection_create()
            elif parsed.path == "/api/memories/import-static":
                self._api_memories_import_static()
            elif parsed.path == "/api/chat":
                self._api_chat()
            elif parsed.path in ("/api/openai/chat", "/api/model-gateway/chat"):
                self._api_openai_chat()
            elif parsed.path in ("/api/openai/config", "/api/model-gateway/config"):
                self._api_openai_config()
            elif parsed.path in ("/api/openai/cloudflare-token", "/api/model-gateway/cloudflare-token"):
                self._api_cloudflare_token()
            elif parsed.path == "/api/model-gateway/conversations" or parsed.path.startswith("/api/model-gateway/conversations/"):
                self._api_model_history_post(parsed.path)
            elif parsed.path == "/api/admin/login":
                self._api_admin_login()
            elif parsed.path == "/api/admin/logout":
                self._api_admin_logout()
            elif parsed.path == "/api/admin/config":
                self._api_admin_config_set()
            elif parsed.path == "/api/resources/prepare":
                self._api_resource_prepare()
            elif parsed.path == "/api/resources/update":
                self._api_resource_update()
            elif parsed.path == "/api/resources/upload":
                self._api_resource_upload()
            elif parsed.path == "/api/resources/delete":
                self._api_resource_delete()
            elif parsed.path == "/api/resources/publish":
                self._api_resource_publish()
            elif parsed.path == "/api/audio/control":
                self._api_audio_control()
            elif parsed.path == "/api/audio/music":
                self._api_audio_music()
            elif parsed.path == "/api/dialogue/messages":
                self._api_dialogue_message()
            elif parsed.path == "/api/dialogue/conversations":
                self._api_dialogue_conversation()
            elif parsed.path == "/api/audio/play-file":
                self._api_audio_play_file(parsed.query)
            elif parsed.path == "/api/audio/firmware":
                self._api_audio_firmware()
            elif parsed.path == "/api/sensors/firmware":
                self._api_sensor_firmware()
            else:
                self._send(404, {"error": "not found"})

        def _is_remote(self):
            """只有“本机来源 IP + 精确本地 Host”才算本地；否则一律按远程处理。
            Host 精确匹配（去端口/去方括号/去尾点），防止 localhost.evil.com
            这类前缀域名 + DNS rebinding 绕过门卫。"""
            host = (self.headers.get("Host") or "").strip().lower().rstrip(".")
            if host.startswith("["):
                end = host.find("]")
                host = host[1:end] if end != -1 else host
            else:
                base, sep, port = host.rpartition(":")
                if sep and port.isdigit():
                    host = base
            local_host = host in ("localhost", "127.0.0.1", "::1")
            client = self.client_address[0]
            local_ip = client in ("127.0.0.1", "::1")
            return not (local_host and local_ip)

        def _gateway_client_ip(self):
            # Only Caddy dials the loopback backend from 127.0.0.2. The public
            # tunnel uses the normal loopback source and cannot assert this header.
            if self.client_address[0] != "127.0.0.2" or "CF-Connecting-IP" in self.headers:
                return None
            forwarded = self.headers.get_all("X-FlitFancy-Direct-IP", [])
            if len(forwarded) != 1:
                return None
            try:
                address = ipaddress.ip_address(forwarded[0])
            except ValueError:
                return None
            if address.is_loopback or any(address in network for network in LAN_NETWORKS):
                return address.compressed
            return None

        def _bridge_stream_allowed(self):
            return self._gateway_client_ip() is not None or (
                not self._is_remote() and "CF-Connecting-IP" not in self.headers and "CF-Ray" not in self.headers
            )

        def _login_client_ip(self):
            """隧道请求按 Cloudflare 注入的真实访客 IP 分别计算登录失败次数。"""
            direct = self._gateway_client_ip()
            if direct is not None:
                return direct
            peer = self.client_address[0]
            try:
                peer_is_loopback = ipaddress.ip_address(peer).is_loopback
            except ValueError:
                peer_is_loopback = False
            if peer_is_loopback and self._is_remote():
                forwarded = (self.headers.get("CF-Connecting-IP") or "").strip()
                try:
                    return ipaddress.ip_address(forwarded).compressed
                except ValueError:
                    pass
            return peer

        def _api_guard(self, method, path):
            """唯一 API 鉴权入口：默认管理员；匿名例外按方法和路径精确匹配。"""
            if (method, path) == ('POST', '/api/admin/login'):
                return True
            if (method, path) in {('POST', '/api/collectors/claim'), ('POST', '/api/collectors/ingest')}:
                if collector_service is None:
                    self._send(503, {"error": "手机采集尚未配置"})
                    return False
                if path == '/api/collectors/claim':
                    return True
                try:
                    self._collector = collector_service.authenticate(self.headers.get('Authorization') or '')
                    return True
                except CollectorError as error:
                    self._send(error.status, {"error": str(error)})
                    return False
            if (method, path) in LOCAL_ANONYMOUS_ROUTES and not self._is_remote():
                return True
            return self._require_admin() is not None

        def _serve_static(self, path):
            if path in ("", "/"):
                path = "/index.html"
            rel = path.lstrip("/")
            target = os.path.normpath(os.path.join(SITE_ROOT, rel))
            if os.path.commonpath([target, SITE_ROOT]) != SITE_ROOT or not os.path.isfile(target):
                self._send(404, {"error": "not found"}, "application/json; charset=utf-8")
                return
            ext = os.path.splitext(target)[1].lower()
            with open(target, "rb") as f:
                body = f.read()
            if ext == ".html":
                # HTML 文档永不缓存：页面内脚本走 ?v= 版本号控制，
                # 文档本身必须每次回源，否则浏览器启发式缓存会滞留旧页面
                self.send_response(200)
                self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header(
                    "Content-Security-Policy",
                    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
                )
                self.send_header(
                    "Permissions-Policy", "camera=(), microphone=(), geolocation=()",
                )
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    pass
                return
            self._send(200, body, MIME.get(ext, "application/octet-stream"))

        def _api_get(self, path, query=""):
            if path in ("/api/workbench/ascrn", "/api/workbench/ascrn/releases"):
                self._api_workbench_ascrn("GET", path.endswith("/releases"))
            elif path == '/api/collectors':
                self._send(200, collector_service.list_devices())
            elif path == '/api/admin/session':
                self._send(200, {"ok": True})
            elif path == '/api/tianxin/turn':
                seq = urllib.parse.parse_qs(query).get("seq", [None])[0]
                if seq is not None and (not re.fullmatch(r"[1-9][0-9]{0,18}", seq) or int(seq) > 2**63 - 1):
                    self._send(400, {"ok": False, "error": "回合编号无效。"})
                elif app.tianxin_turns is None:
                    self._send(503, {"ok": False, "error": "天心记录暂不可用。"})
                else:
                    try:
                        result = app.tianxin_turns.read(int(seq) if seq is not None else None)
                        self._send(200, {"ok": True, **result})
                    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError):
                        self._send(503, {"ok": False, "error": "天心记录暂不可用。"})
            elif path in ('/api/openai/status', '/api/model-gateway/status'):
                try:
                    provider = (urllib.parse.parse_qs(query).get("provider") or [None])[0]
                    self._send(200, {"ok": True, **public_status(_read_local_cfg(), provider=provider), "local_model_ui_version": 2, "local_attachment_version": 1})
                except OpenAIError as exc:
                    self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})
            elif path in ('/api/model-gateway/catalog', '/api/model-gateway/usage'):
                try:
                    result = model_catalog(_read_local_cfg()) if path.endswith('/catalog') else model_usage(_read_local_cfg())
                    self._send(200, {"ok": True, **result})
                except OpenAIError as exc:
                    self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})
            elif path == '/api/consultations':
                params = urllib.parse.parse_qs(query)
                after = (params.get("after") or ["0"])[0]
                if not after.isdigit() or len(after) > 18:
                    self._send(400, {"ok": False, "error": "咨询记录游标无效。"})
                elif consultation_service is None:
                    self._send(503, {"ok": False, "error": "咨询记录暂不可用。"})
                else:
                    try:
                        self._send(200, {"ok": True, "events": consultation_service.list_events(int(after))})
                    except (OSError, sqlite3.Error, ValueError):
                        self._send(503, {"ok": False, "error": "咨询记录暂不可用。"})
            elif path.startswith('/api/consultations/'):
                match = re.fullmatch(r"/api/consultations/([^/]+)/attachments/([^/]+)", path)
                if not match or consultation_service is None:
                    self._send(404, {"ok": False, "error": "未找到附件。"})
                else:
                    try:
                        self._send(200, {"ok": True, "attachment": consultation_service.get_attachment(match.group(1), match.group(2))})
                    except (FileNotFoundError, ValueError):
                        self._send(404, {"ok": False, "error": "未找到附件。"})
                    except (OSError, sqlite3.Error):
                        self._send(503, {"ok": False, "error": "附件暂不可用。"})
            elif path.startswith('/api/dialogue/attachments/'):
                match = re.fullmatch(r"/api/dialogue/attachments/([^/]+)(?:/([^/]+))?", path)
                conversation = (urllib.parse.parse_qs(query).get("conversation_id") or [""])[0]
                if not match or not conversation or len(conversation) > 128:
                    self._send(404, {"ok": False, "error": "未找到附件。"})
                else:
                    try:
                        store = WebDialogueAttachments()
                        if match.group(2):
                            self._send(200, {"ok": True, "attachment": store.get(match.group(1), match.group(2), conversation)})
                        else:
                            self._send(200, {"ok": True, "attachments": store.metadata(match.group(1), conversation)})
                    except (FileNotFoundError, ValueError):
                        self._send(404, {"ok": False, "error": "未找到附件。"})
                    except (OSError, sqlite3.Error):
                        self._send(503, {"ok": False, "error": "附件暂不可用。"})
            elif path == '/api/model-gateway/conversations' or path.startswith('/api/model-gateway/conversations/'):
                self._api_model_history_get(path, query)
            elif path == '/api/refresh/status':
                self._send(200, refresh_registry.snapshot())
            elif path.startswith('/api/activity/'):
                self._api_activity_get(path, query)
            elif path.startswith("/api/flitime/"):
                self._api_flitime(path, query, "GET")
            elif path.startswith("/api/bridge/"):
                self._api_bridge_get(path, query)
            elif path == "/api/launcher":
                try:
                    self._send(200, launcher_service.catalog())
                except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                    self._send(503, {"ok": False, "error": "本机启动区暂时不可用"})
            elif path == "/api/status":
                n_sensors, n_notes = _status_counts()
                heartbeat = service_status()
                self._send(200, {
                    "name": "flitfancy",
                    "time": now_iso(),
                    "capabilities": {"refresh_ledger": 1, "resource_edit": 1, "heart_rate": 1},
                    "services": {
                        "backend": True,
                        "listener": heartbeat["listener"],
                        "audio": heartbeat["audio"],
                        "tunnel": heartbeat["tunnel"],
                    },
                    "sensor_rows": n_sensors,
                    "sensor_retention_days": SENSOR_RETENTION_DAYS,
                    "notes": n_notes,
                    "chat_enabled": cfg_bool(_read_local_cfg().get("chat_enabled"), True),
                    "dialogue_enabled": cfg_bool(_read_local_cfg().get("dialogue_enabled"), True),
                    "protocol_name": protocol_name(),
                    "msg": "flitfancy 在线 · 已记录 %d 条感知数据 · %d 条笔记" % (n_sensors, n_notes),
                })
            elif path == "/api/audio/status":
                self._send(200, audio_service.status())
            elif path == "/api/audio/history":
                params = urllib.parse.parse_qs(query)
                try:
                    self._send(200, audio_service.history(
                        (params.get('span') or ['24h'])[0],
                        (params.get('end') or [None])[0]))
                except Exception as exc:
                    self._send(getattr(exc, 'status', 502), {'error': str(exc)})
            elif path == "/api/audio/recording":
                params = urllib.parse.parse_qs(query)
                self._api_audio_recording((params.get("name") or [""])[0])
            elif path == "/api/resources":
                try:
                    resources = resource_service.list_resources()
                except OSError:
                    self._send(503, {"ok": False, "error": "资源清单暂时无法读取"})
                    return
                self._send(200, {"resources": resources})
            elif path == "/api/sensors/device":
                self._send(200, sensor_device_service.status())
            elif path == "/api/sensors/heart-rate":
                con = db()
                try:
                    rows = latest_sensor_rows(con, "CH6")
                finally:
                    con.close()
                self._send(200, {"rows": [sensor_row_public(dict(r)) for r in rows]})
            elif path == "/api/sensors/heart-rate/history":
                params = urllib.parse.parse_qs(query)
                hours_text = (params.get("hours") or ["24"])[0]
                hours = int(hours_text) if hours_text.isdigit() else 24
                self._send(200, {"ok": True, "channel": "CH6", "hours": min(72, max(1, hours)),
                                 "buckets": compute_history_buckets(min(72, max(1, hours)), "CH6")})
            elif path == "/api/sensors/latest":
                con = db()
                try:
                    rows = latest_sensor_rows(con)
                finally:
                    con.close()
                self._send(200, {"rows": [sensor_row_public(dict(r)) for r in rows]})
            elif path == "/api/sensors/history":
                params = urllib.parse.parse_qs(query)
                channel = (params.get("channel") or [""])[0].strip().upper()
                hours_text = (params.get("hours") or [""])[0]
                hours = int(hours_text) if hours_text.isdigit() else 0
                if channel == "CH6":
                    self._send(403, {"error": "心率历史请使用登录后的私人接口"})
                    return
                if channel and 1 <= hours <= 72:
                    # 24 小时总览：按 10 分钟桶聚合该通道的均值/最小/最大。
                    self._send(200, {
                        "ok": True,
                        "channel": channel,
                        "hours": hours,
                        "buckets": compute_history_buckets(hours, channel),
                    })
                    return
                con = db()
                rows = con.execute(
                    "SELECT * FROM sensors WHERE channel != 'CH6' ORDER BY id DESC LIMIT 300"
                ).fetchall()
                con.close()
                self._send(200, {"rows": [sensor_row_public(dict(r)) for r in rows]})
            elif path == "/api/notes":
                con = db()
                rows = con.execute(
                    "SELECT * FROM notes ORDER BY id DESC LIMIT 50"
                ).fetchall()
                con.close()
                self._send(200, {"rows": [dict(r) for r in rows]})
            elif path == "/api/memories":
                # 滞留记录的补传由后台 _history_sync_loop 负责，GET 不做外部同步
                # （避免每次打开页面都阻塞在 Worker 网络调用上）。
                con = db()
                rows = con.execute(
                    "SELECT " + MEMORIES_SELECT + " FROM memories "
                    "ORDER BY memory_time DESC, id DESC LIMIT 200"
                ).fetchall()
                con.close()
                self._send(200, {"ok": True, "rows": [dict(r) for r in rows]})
            elif path == "/api/anchors":
                # 滞留记录的补传由后台 _history_sync_loop 负责，GET 不做外部同步。
                con = db()
                rows = con.execute(
                    """SELECT uid, anchor_time AS time, time_precision AS precision,
                              horizon, project, title, content, badge, badge_kind, synced
                       FROM anchors
                       WHERE uid GLOB 'legacy-anchor-*' OR id IN (
                           SELECT id FROM anchors WHERE uid NOT GLOB 'legacy-anchor-*'
                           ORDER BY anchor_time DESC, id DESC LIMIT 200
                       )
                       ORDER BY anchor_time DESC, id DESC"""
                ).fetchall()
                con.close()
                self._send(200, {"ok": True, "rows": [dict(r) for r in rows]})
            elif path == "/api/essays/featured":
                self._send(200, essay_service.featured_snapshot())
            elif path == "/api/essays":
                self._send(200, essay_service.public_catalog())
            elif path == "/api/admin/essays":
                self._send(200, essay_service.admin_catalog())
            elif path == "/api/observations":
                self._send(200, observation_service.public_catalog())
            elif path == "/api/admin/observations":
                self._send(200, observation_service.admin_observations())
            elif path == "/api/admin/observation-links":
                self._send(200, observation_service.admin_links())
            elif path == "/api/reflections":
                self._send(200, {
                    "ok": True,
                    "reflections": normalize_reflections(
                        _read_local_cfg().get("reflections") or []
                    ),
                })
            elif path == "/api/admin/config":
                self._api_admin_config_get()
            elif path == "/api/visits":
                self._api_visits()
            else:
                self._send(404, {"error": "unknown api"})

        def _api_collectors_post(self, path):
            body = self._json_body()
            if body is None:
                return
            try:
                if path == '/api/collectors/pairing':
                    self._send(200, collector_service.create_pairing(body))
                elif path == '/api/collectors/revoke':
                    self._send(200, collector_service.revoke(body))
                elif path == '/api/collectors/claim':
                    self._send(200, collector_service.claim(body, self._login_client_ip()))
                elif path == '/api/collectors/ingest':
                    response, rows = collector_service.ingest_batch(self._collector, body)
                    maybe_prune_sensor_history()
                    if rows or response['duplicates']:
                        # Sync the authoritative live view, never the old batch
                        # that just arrived from an offline phone.
                        con = db()
                        try:
                            snapshots = [sensor_row_public(dict(row)) for row in latest_sensor_rows(con)]
                        finally:
                            con.close()
                        queue_public_sensor_sync(snapshots)
                    self._send(200, response)
                else:
                    self._send(404, {"error": "unknown collector action"})
            except CollectorError as error:
                self._send(error.status, {"error": str(error)})
            except (OSError, sqlite3.Error):
                self._send(503, {"error": "样本尚未完整存储，请保留缓存并重试"})

        def _api_ingest(self):
            body = self._read_body()
            if not body:
                self._send(400, {"error": "empty body"})
                return
            text = body.decode("utf-8", errors="replace").strip()
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type == "application/json" or text.startswith(("{", "[")):
                try:
                    data = json.loads(body)
                except ValueError:
                    self._send(400, {"error": "bad json"})
                    return
                rows = data if isinstance(data, list) else [data]
                if any(not isinstance(row, dict) for row in rows):
                    self._send(400, {"error": "sensor rows must be JSON objects"})
                    return
                ingest = ingest_json
            else:
                rows = text.splitlines()
                ingest = ingest_csv_line
            board = (self.headers.get("X-Firefly-Board") or "").strip()[:80] or None
            saved_rows = []
            with closing(db()) as con, con:
                for row in rows:
                    saved = ingest(row, board=board, con=con)
                    if saved:
                        saved_rows.append(saved)
                    elif ingest is ingest_json:
                        con.rollback()
                        self._send(400, {"error": "sensor row is missing channel or sensor"})
                        return
            maybe_prune_sensor_history()
            queue_public_sensor_sync(saved_rows)
            self._send(200, {"ok": True, "ingested": len(saved_rows)})

        def _api_command(self):
            data = self._json_body()
            command = (data.get("command") or "").strip() if data else ""
            if not command or len(command) > 200:
                self._send(400, {"error": "command required (max 200 chars)"})
                return
            con = db()
            con.execute(
                "INSERT INTO commands(ts, command, status) VALUES(?,?,?)",
                (now_iso(), command, "queued"),
            )
            con.commit()
            con.close()
            self._send(200, {
                "ok": True,
                "command": command,
                "note": "已记入命令队列（串口/网络转发将在下一步接入）",
            })

        def _api_note_create(self):
            data = self._json_body()
            if data is None:
                return
            content = (data.get("content") or "").strip()
            if not content:
                self._send(400, {"error": "content required"})
                return
            author = (data.get("author") or "console").strip()[:40]
            con = db()
            con.execute(
                "INSERT INTO notes(ts, author, content) VALUES(?,?,?)",
                (now_iso(), author, content[:2000]),
            )
            con.commit()
            con.close()
            self._send(200, {"ok": True})

        def _api_memories_import_static(self):
            """把旅途页 HTML 里的老静态日记一次性导入本地库（幂等）：
            uid 由日期+序号确定生成，重复导入走 INSERT OR IGNORE 自动跳过。
            导入后随 sync_pending_memories 自动补传云端。"""
            data = self._json_body()
            if data is None:
                return
            entries = data.get("entries")
            if not isinstance(entries, list) or len(entries) > 200:
                self._send(400, {"error": "entries required"})
                return
            con = db()
            imported = 0
            for idx, item in enumerate(entries):
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()
                date_text = str(item.get("date") or "").strip()
                if not content or len(content) > 4000:
                    continue
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
                    continue
                uid = "static-%s-%03d" % (date_text, idx)
                cur = con.execute(
                    """INSERT OR IGNORE INTO memories(
                           uid, created_at, memory_time, time_precision, memory_date,
                           perspective, source, title, content, synced
                       ) VALUES(?,?,?,?,?,?,?,?,?,0)""",
                    (
                        uid, now_iso(), date_text + "T00:00:00+08:00", "date",
                        date_text, "me", "manual", "", content,
                    ),
                )
                imported += cur.rowcount
            con.commit()
            con.close()
            if imported:
                sync_pending_memories()
            self._send(200, {"ok": True, "imported": imported})

        def _api_memory_create(self):
            data = self._json_body()
            if data is None:
                return
            if "date" in data or "title" in data:
                self._send(400, {
                    "ok": False,
                    "error": "date/title 已停止支持，请使用 time/content",
                })
                return
            perspective = (data.get("perspective") or "").strip()
            source = (data.get("source") or "manual").strip()
            memory_time_text = (data.get("time") or "").strip()
            content = (data.get("content") or "").strip()
            time_precision = "second"
            # 时间宽松归一：接受"仅日期""到分钟""完整"三种粒度，
            # 缺省部分补齐（输入框本应给完整秒，此处理兜底手输）。
            try:
                if len(memory_time_text) == 10:
                    datetime.strptime(memory_time_text, "%Y-%m-%d")
                    memory_time_text += "T00:00:00+08:00"
                    time_precision = "date"
                elif len(memory_time_text) == 16 and memory_time_text[10] == "T":
                    datetime.strptime(memory_time_text, "%Y-%m-%dT%H:%M")
                    memory_time_text += ":00+08:00"
                parsed_time = datetime.fromisoformat(memory_time_text.replace("Z", "+00:00"))
                if parsed_time.tzinfo is None:
                    parsed_time = parsed_time.replace(tzinfo=CST)
                memory_time = parsed_time.astimezone(CST).isoformat(timespec="seconds")
            except (TypeError, ValueError):
                self._send(400, {
                    "ok": False,
                    "error": "time 格式不正确，例如 2026-08-13T21:30:05",
                })
                return
            if perspective not in ("me", "her"):
                self._send(400, {"ok": False, "error": "perspective 必须是 me 或 her"})
                return
            if source not in ("manual", "firefly"):
                self._send(400, {"ok": False, "error": "source 必须是 manual 或 firefly"})
                return
            if not content or len(content) > 4000:
                self._send(400, {"ok": False, "error": "内容不能为空，且不能超过 4000 字"})
                return

            # 带 uid = 编辑既有条目；不带 = 新建。两条路径共用同一套校验。
            edit_uid = (data.get("uid") or "").strip()
            if edit_uid and not re.match(r"^[a-zA-Z0-9_-]{16,80}$", edit_uid):
                self._send(400, {"ok": False, "error": "invalid uid"})
                return
            con = db()
            if edit_uid:
                cur = con.execute(
                    """UPDATE memories SET memory_time=?, time_precision=?, memory_date=?,
                           perspective=?, source=?, content=?, synced=0,
                           sync_revision=sync_revision+1 WHERE uid=?""",
                    (
                        memory_time, time_precision, memory_time[:10],
                        perspective, source, content, edit_uid,
                    ),
                )
                con.commit()
                con.close()
                if cur.rowcount == 0:
                    self._send(404, {"ok": False, "error": "要编辑的日记不存在"})
                    return
                uid_value = edit_uid
                updated = True
            else:
                record = {
                    "uid": secrets.token_hex(16),
                    "created_at": now_iso(),
                    "memory_time": memory_time,
                    "time_precision": time_precision,
                    "memory_date": memory_time[:10],
                    "perspective": perspective,
                    "source": source,
                    "title": "",
                    "content": content,
                }
                con.execute(
                    """INSERT INTO memories(
                           uid, created_at, memory_time, time_precision, memory_date, perspective,
                           source, title, content, synced
                       ) VALUES(?,?,?,?,?,?,?,?,?,0)""",
                    (
                        record["uid"], record["created_at"], record["memory_time"],
                        record["time_precision"], record["memory_date"], record["perspective"],
                        record["source"], record["title"], record["content"],
                    ),
                )
                con.commit()
                con.close()
                uid_value = record["uid"]
                updated = False

            _, sync_note = sync_pending_memories()
            con = db()
            saved = con.execute(
                """SELECT uid, memory_time AS time, time_precision AS precision,
                          perspective, content, synced
                   FROM memories WHERE uid = ?""",
                (uid_value,),
            ).fetchone()
            con.close()
            saved = dict(saved)
            self._send(200 if updated else 201, {
                "ok": True,
                "updated": updated,
                "memory": saved,
                "public_sync": bool(saved["synced"]),
                "public_sync_note": sync_note,
            })


        def _api_anchor_create(self):
            data = self._json_body()
            if data is None:
                return
            edit_uid = str(data.get("uid") or "").strip()
            if edit_uid and not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", edit_uid):
                self._send(400, {"ok": False, "error": "invalid uid"})
                return
            card = False
            if edit_uid.startswith("legacy-anchor-"):
                try:
                    with open(os.path.join(SITE_ROOT, "journal.html"), encoding="utf-8") as source:
                        card = edit_uid in re.findall(r'data-anchor-uid="([a-zA-Z0-9_-]+)"', source.read())
                except OSError:
                    pass
                if not card:
                    self._send(404, {"ok": False, "error": "要编辑的锚点不存在"})
                    return
            title = str(data.get("title") or "").strip()
            content = str(data.get("content") or "").strip()
            badge = str(data.get("badge") or "").strip() if card else ""
            badge_kind = str(data.get("badge_kind") or "").strip() if card else ""
            anchor_time = str(data.get("time") or "").strip()
            horizon = str(data.get("horizon") or "").strip()
            project = str(data.get("project") or "").strip()
            if not title or not content:
                self._send(400, {"error": "标题和内容都要填写"})
                return
            if len(title) > 120 or len(content) > 4000:
                self._send(400, {"error": "标题或内容过长"})
                return
            if card and (not badge or len(badge) > 32 or badge_kind not in ("done", "doing", "dream")):
                self._send(400, {"error": "请填写状态文字并选择状态样式"})
                return
            if horizon not in ("now", "future"):
                self._send(400, {"error": "时间视角必须是 now 或 future"})
                return
            if project not in ("firefly", "skywork", "flitfancy"):
                self._send(400, {"error": "请选择锚点所属项目"})
                return
            time_precision = "second"
            if card:
                # 原卡片没有日期；编辑后仍保留原来的无日期格式。
                anchor_time = ""
                time_precision = "none"
            elif not anchor_time:
                anchor_time = now_iso()
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", anchor_time):
                anchor_time += "T00:00:00+08:00"
                time_precision = "date"
            if not card and not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})?",
                anchor_time,
            ):
                self._send(400, {"error": "时间格式不正确"})
                return
            if not card and not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", anchor_time):
                anchor_time += "+08:00"
            # 带 uid = 编辑既有锚点；不带 = 新建。
            con = db()
            if card:
                # 第一次编辑把原卡片存为覆盖记录，之后按同一 uid 原位更新。
                con.execute(
                    """INSERT INTO anchors(uid, created_at, anchor_time, time_precision,
                           horizon, project, title, content, badge, badge_kind, synced)
                       VALUES(?,?,?,?,?,?,?,?,?,?,0)
                       ON CONFLICT(uid) DO UPDATE SET anchor_time=excluded.anchor_time,
                           time_precision=excluded.time_precision, horizon=excluded.horizon,
                           project=excluded.project, title=excluded.title, content=excluded.content,
                            badge=excluded.badge, badge_kind=excluded.badge_kind, synced=0,
                            sync_revision=anchors.sync_revision+1""",
                    (edit_uid, now_iso(), anchor_time, time_precision, horizon, project,
                     title, content, badge, badge_kind),
                )
                con.commit()
                con.close()
                uid_value = edit_uid
                updated = True
            elif edit_uid:
                cur = con.execute(
                    """UPDATE anchors SET anchor_time=?, time_precision=?, horizon=?, project=?,
                           title=?, content=?, synced=0, sync_revision=sync_revision+1 WHERE uid=?""",
                    (anchor_time, time_precision, horizon, project,
                     title, content, edit_uid),
                )
                con.commit()
                con.close()
                if cur.rowcount == 0:
                    self._send(404, {"ok": False, "error": "要编辑的锚点不存在"})
                    return
                uid_value = edit_uid
                updated = True
            else:
                record = {
                    "uid": secrets.token_hex(16),
                    "created_at": now_iso(),
                    "anchor_time": anchor_time,
                    "time_precision": time_precision,
                    "horizon": horizon,
                    "project": project,
                    "title": title,
                    "content": content,
                }
                con.execute(
                    """INSERT INTO anchors(
                           uid, created_at, anchor_time, time_precision, horizon, project,
                           title, content, synced
                       ) VALUES(?,?,?,?,?,?,?,?,0)""",
                    (
                        record["uid"], record["created_at"], record["anchor_time"],
                        record["time_precision"], record["horizon"], record["project"],
                        record["title"], record["content"],
                    ),
                )
                con.commit()
                con.close()
                uid_value = record["uid"]
                updated = False

            _, sync_note = sync_pending_anchors()
            con = db()
            saved = con.execute(
                """SELECT uid, anchor_time AS time, time_precision AS precision,
                          horizon, project, title, content, badge, badge_kind, synced
                   FROM anchors WHERE uid = ?""",
                (uid_value,),
            ).fetchone()
            con.close()
            saved = dict(saved)
            self._send(200 if updated else 201, {
                "ok": True,
                "updated": updated,
                "anchor": saved,
                "public_sync": bool(saved["synced"]),
                "public_sync_note": sync_note,
            })

        def _api_essay_feature(self):
            data = self._json_body()
            if data is None:
                return
            status, payload = essay_service.feature_essay(data)
            self._send(status, payload)

        def _api_essay_create(self):
            data = self._json_body()
            if data is None:
                return
            status, payload = essay_service.save_essay(data)
            self._send(status, payload)

        def _api_activity_get(self, path, query):
            try:
                if path not in ('/api/activity/summary', '/api/activity/export'):
                    self._send(404, {'ok': False, 'error': '接口不存在'})
                    return
                params = urllib.parse.parse_qs(query)
                try:
                    days = int(params.get('days', ['30' if path.endswith('/export') else '7'])[0])
                except ValueError:
                    self._send(400, {'ok': False, 'error': '请选择有效的统计天数'})
                    return
                end = params.get('end', [None])[0]
                result = activity_service.export(days=days, end=end) if path.endswith('/export') else activity_service.summary(days=days, end=end)
                self._send(200, result)
            except ActivityError as error:
                self._send(error.status, {'ok': False, 'error': str(error)})
            except (OSError, sqlite3.Error):
                self._send(503, {'ok': False, 'error': '电脑使用归档暂时不可用'})

        def _api_bridge_get(self, path, query):
            try:
                params = urllib.parse.parse_qs(query)
                if path == "/api/bridge/status":
                    result = bridge_service.status()
                elif path == "/api/bridge/config":
                    result = bridge_service.config()
                    result.update(upload_mode="stream" if self._bridge_stream_allowed() else "parallel",
                                  upload_window=UPLOAD_WINDOW)
                elif path == "/api/bridge/transfers":
                    try:
                        wait_ms = int(params.get("wait_ms", ["0"])[0])
                    except ValueError:
                        raise BridgeError("等待时间无效") from None
                    result = bridge_service.status(params.get("id", [""])[0], wait_ms=wait_ms)
                else:
                    raise BridgeError("接口不存在", 404)
                self._send(200, result)
            except BridgeError as error:
                self._send(error.status, {"ok": False, "error": str(error)})
            except OSError:
                self._send(503, {"ok": False, "error": "桥接状态暂时不可用"})

        def _api_bridge_post(self, path, query):
            try:
                if path in ("/api/bridge/transfers/chunk", "/api/bridge/transfers/part", "/api/bridge/transfers/stream"):
                    method = path.rsplit("/", 1)[-1]
                    if method == "stream" and not self._bridge_stream_allowed():
                        raise BridgeError("请从本机或局域网直连入口使用流式上传", 403)
                    lengths = self.headers.get_all("Content-Length", [])
                    if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,11}", lengths[0]):
                        raise BridgeError("二进制上传必须提供唯一的 Content-Length")
                    params = urllib.parse.parse_qs(query)
                    try:
                        offset = int(params.get("offset", [""])[0])
                    except ValueError:
                        raise BridgeError("上传偏移无效") from None
                    receive = {"chunk": bridge_service.chunk, "part": bridge_service.upload_part,
                               "stream": bridge_service.upload_stream}[method]
                    result = receive(params.get("id", [""])[0], offset, int(lengths[0]), self.rfile)
                else:
                    data = self._json_body()
                    if data is None:
                        return
                    if path == "/api/bridge/config":
                        result = bridge_service.configure(data)
                    elif path == "/api/bridge/test":
                        result = bridge_service.test_connection()
                    elif path == "/api/bridge/directories":
                        result = bridge_service.directories(data)
                    elif path == "/api/bridge/transfers":
                        result = bridge_service.begin(data)
                    elif path == "/api/bridge/batches":
                        result = bridge_service.begin_batch(data)
                    elif path == "/api/bridge/transfers/commit":
                        result = bridge_service.commit(data.get("id", ""))
                    elif path == "/api/bridge/transfers/cancel":
                        result = bridge_service.cancel(data.get("id", ""))
                    else:
                        raise BridgeError("接口不存在", 404)
                self._send(202 if path.endswith(("/test", "/commit", "/directories")) else 200, result)
            except BridgeError as error:
                self._send(error.status, {"ok": False, "error": str(error)})
            except OSError:
                self._send(503, {"ok": False, "error": "桥接设置或暂存文件无法保存"})

        def _api_launcher_post(self, path):
            data = self._json_body()
            if data is None:
                return
            try:
                if path == "/api/launcher/save":
                    result = launcher_service.save(data)
                elif path == "/api/launcher/delete":
                    result = launcher_service.delete(str(data.get("id") or ""))
                elif path == "/api/launcher/run":
                    result = launcher_service.enqueue("launch", str(data.get("id") or ""))
                elif path == "/api/launcher/pick":
                    result = launcher_service.enqueue("pick")
                elif path == "/api/launcher/resolve":
                    result = launcher_service.resolve_drop(data.get("name", ""))
                else:
                    self._send(404, {"ok": False, "error": "not found"})
                    return
                self._send(200, result)
            except LauncherError as error:
                self._send(error.status, {"ok": False, "error": str(error)})
            except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
                self._send(503, {"ok": False, "error": "本机启动区暂时不可用，请检查桌面助手"})

        def _api_observation_create(self):
            data = self._json_body()
            if data is None:
                return
            status, payload = observation_service.save_observation(data)
            self._send(status, payload)

        def _api_observation_link_create(self):
            data = self._json_body()
            if data is None:
                return
            status, payload = observation_service.save_link(data)
            self._send(status, payload)

        def _api_reflection_create(self):
            data = self._json_body()
            if data is None:
                return
            # 整表替换沿用列表编辑器的契约。单条追加需要原子读改写。
            if isinstance(data.get("reflections"), list):
                rows = normalize_reflections(data["reflections"])
                ai_config_save({"reflections": rows})
            else:
                text = str(data.get("content") or "").strip()[:120]
                if not text:
                    self._send(400, {"error": "随笔内容不能为空"})
                    return
                cfg = ai_config_save(lambda current: {
                    "reflections": normalize_reflections(
                        normalize_reflections(current.get("reflections")) + [text]
                    ),
                })
                rows = cfg["reflections"]
            ok, note = sync_public_config({"reflections": rows})
            self._send(201, {
                "ok": True,
                "reflections": rows,
                "public_sync": ok,
                "public_sync_note": note,
            })

        def _api_openai_config(self):
            data = self._json_body()
            if data is None:
                return
            try:
                self._send(200, {"ok": True, **save_gateway_config(_read_local_cfg(), data)})
            except OpenAIError as exc:
                self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})

        def _api_cloudflare_token(self):
            data = self._json_body()
            if data is None:
                return
            try:
                bootstrap_secret_manager(data.get("token"))
                self._send(200, {"ok": True})
            except OpenAIError as exc:
                self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})

        def _api_model_history_get(self, path, query):
            if model_history_service is None:
                self._send(503, {"ok": False, "error": "对话历史暂不可用。"})
                return
            params = urllib.parse.parse_qs(query)
            try:
                attachment = re.fullmatch(r"/api/model-gateway/conversations/([^/]+)/attachments/([^/]+)", path)
                if attachment:
                    self._send(200, {"ok": True, "attachment": model_history_service.get_attachment(attachment.group(1), attachment.group(2))})
                    return
                def number(name, default=None):
                    value = (params.get(name) or [None])[0]
                    if value is None:
                        return default
                    if not value.isdigit() or len(value) > 9:
                        raise ModelHistoryError("历史查询参数无效。")
                    return int(value)
                limit = number("limit", 50)
                if path == "/api/model-gateway/conversations":
                    result = model_history_service.list_conversations(offset=number("offset", 0), limit=limit)
                else:
                    identifier = path.removeprefix("/api/model-gateway/conversations/")
                    result = model_history_service.get_conversation(identifier, before=number("before"), limit=limit)
                self._send(200, {"ok": True, **result})
            except ModelHistoryError as exc:
                self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})
            except (OSError, sqlite3.Error):
                self._send(503, {"ok": False, "error": "对话历史暂不可用。"})

        def _api_model_history_post(self, path):
            data = self._json_body(limit=14 * 1024 * 1024 if path.endswith("/turns") else 1_000_000)
            if data is None:
                return
            if model_history_service is None:
                self._send(503, {"ok": False, "error": "对话历史暂不可用。"})
                return
            try:
                if path == "/api/model-gateway/conversations":
                    self._send(200, {"ok": True, "conversation": model_history_service.create_conversation(data.get("id"))})
                    return
                match = re.fullmatch(r"/api/model-gateway/conversations/([^/]+)/turns", path)
                if not match:
                    self._send(404, {"ok": False, "error": "未找到该接口。"})
                    return
                result = model_history_service.send(match.group(1), data.get("request_id"), data.get("text"), data.get("profile_id"),
                    provider=data.get("provider"), model=data.get("model"), effort=data.get("effort"), context_policy=data.get("context_policy"),
                    attachments=data.get("attachments"), image_generation=data.get("image_generation"))
                self._send(202 if result["state"] == "pending" else 200, {"ok": True, **result})
            except (ModelHistoryError, OpenAIError) as exc:
                self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})
            except (OSError, sqlite3.Error):
                self._send(503, {"ok": False, "error": "对话历史暂不可用。"})

        def _api_openai_chat(self):
            data = self._json_body()
            if data is None:
                return
            try:
                result = ask_openai(data.get("messages"), _read_local_cfg(), profile_id=data.get("profile_id"),
                    provider=data.get("provider"), model=data.get("model"), effort=data.get("effort"))
                self._send(200, {"ok": True, **result})
            except OpenAIError as exc:
                self._send(exc.status, {"ok": False, "error": str(exc), "code": exc.code})

        def _api_chat(self):
            data = self._json_body()
            if data is None:
                return
            messages = data.get("messages") or []
            messages = [
                m for m in messages
                if isinstance(m, dict)
                and m.get("role") in ("user", "assistant")
                and isinstance(m.get("content"), str)
                and m["content"].strip()
                and len(m["content"]) <= 4000
            ][-20:]
            if not messages:
                self._send(400, {"error": "messages required"})
                return
            if not cfg_bool(_read_local_cfg().get("chat_enabled"), True):
                self._send(403, {"ok": False, "error": "AI 对话已由管理员关闭"})
                return
            cfg = ai_config()
            if not cfg["api_key"]:
                self._send(503, {
                    "ok": False,
                    "error": "AI 尚未配置：请在 backend/ai_local.json 填入 api_key（或设置环境变量 FLITFANCY_AI_KEY）",
                })
                return
            messages_payload = list(messages)
            if cfg["system"]:
                messages_payload.insert(0, {"role": "system", "content": cfg["system"]})
            payload = {
                "model": cfg["model"],
                "messages": messages_payload,
                "stream": False,
            }
            url = cfg["base_url"] + "/chat/completions"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + cfg["api_key"],
                },
            )
            try:
                with AI_OPENER.open(req, timeout=90) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", errors="replace")[:300]
                self._send(502, {
                    "ok": False,
                    "error": "AI 服务返回错误（检查 api_key / model / 余额）",
                    "detail": detail,
                })
                return
            except urllib.error.URLError as e:
                self._send(502, {
                    "ok": False,
                    "error": "无法连接 AI 服务（检查 base_url 与网络）",
                    "detail": str(e.reason),
                })
                return
            try:
                reply = result["choices"][0]["message"]["content"].strip()
            except (KeyError, IndexError, TypeError):
                self._send(502, {
                    "ok": False,
                    "error": "AI 服务返回格式异常",
                    "detail": str(result)[:300],
                })
                return
            self._send(200, {"ok": True, "reply": reply})

        def _api_workbench_ascrn(self, method, releases):
            endpoint = "/api/mobile-release" if releases else "/api/mobile-release/online"
            body = None
            if method == "POST":
                data = self._json_body()
                if data is None:
                    return
                field = "filename" if releases else "online"
                value = data.get(field)
                if not isinstance(value, str if releases else bool):
                    self._send(400, {"error": "请选择安装包。" if releases else "请选择 ASCRN 在线状态。"})
                    return
                body = json.dumps({field: value})
            try:
                with closing(HTTPConnection("127.0.0.1", 8742, timeout=4)) as connection:
                    connection.request(method, endpoint, body, headers={"Content-Type": "application/json"})
                    response = connection.getresponse()
                    payload = json.loads(response.read(65536))
                    if response.status >= 400:
                        self._send(response.status, {"error": payload.get("error", "ASCRN 操作未完成。")})
                        return
                    if releases:
                        payload = {key: payload.get(key) for key in ("release", "candidates", "ready", "publish")}
                    elif not isinstance(payload.get("online"), bool):
                        raise ValueError("ASCRN response format")
            except (OSError, HTTPException, AttributeError, TypeError, ValueError):
                self._send(503, {"error": "暂时连不上 ASCRN，请检查本机服务。"})
                return
            self._send(response.status, payload)

        def _admin_token_from_request(self):
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return ""

        def _require_admin(self):
            token = self._admin_token_from_request()
            if not token or not admin_token_valid(token, self._login_client_ip()):
                self._send(401, {"ok": False, "error": "未登录或登录已过期"})
                return None
            return token

        def _api_admin_login(self):
            data = self._json_body()
            if data is None:
                return
            username = (data.get("username") or "").strip()
            password = data.get("password") or ""
            if not username or not password:
                self._send(400, {"ok": False, "error": "请输入用户名和密码"})
                return
            ok, payload = admin_login(self._login_client_ip(), username, password)
            if ok:
                self._send(200, {"ok": True, "token": payload})
            else:
                self._send(403, {"ok": False, "error": payload})

        def _api_admin_logout(self):
            token = self._admin_token_from_request()
            if token:
                admin_logout(token)
            self._send(200, {"ok": True})

        def _api_admin_config_get(self):
            cfg = _read_local_cfg()
            self._send(200, {
                "ok": True,
                "model": cfg.get("model") or "",
                "chat_enabled": cfg_bool(cfg.get("chat_enabled"), True),
                "quick_links": cfg.get("quick_links") or [],
                "reflections": normalize_reflections(cfg.get("reflections") or []),
            })

        def _fetch_worker_json(self, endpoint):
            """带着管理员令牌请求公网 Worker（api.flitfancy.com）并返回 JSON。"""
            data, error, detail = _worker_client.get_json(endpoint)
            if error:
                payload = {"ok": False, "error": error}
                if detail:
                    payload["detail"] = detail
                self._send(502, payload)
                return None
            return data

        def _api_resource_update(self):
            data = self._json_body()
            if data is None:
                return
            try:
                entry = resource_service.update_card(data)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except LookupError as exc:
                self._send(404, {"ok": False, "error": str(exc)})
                return
            except OSError:
                self._send(503, {"ok": False, "error": "资源信息暂时无法保存，请重试"})
                return
            self._send(200, {"ok": True, "entry": entry})

        def _api_resource_prepare(self):
            data = self._json_body()
            if data is None:
                return
            try:
                result = resource_service.begin_upload(data)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except OSError:
                self._send(503, {"ok": False, "error": "资源清单或暂存目录暂不可用"})
                return
            self._send(200, {"ok": True, **result})

        def _api_resource_upload(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            token = (query.get("token") or [""])[0].strip()
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send(400, {"ok": False, "error": "非法的 Content-Length"})
                return
            if length < 0 or length > 500 * 1024 * 1024:
                self._send(400, {"ok": False, "error": "文件超出 500MB 上限"})
                return
            try:
                target, meta = resource_service.upload_target(token)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            try:
                if length != meta["size"]:
                    raise ValueError("文件长度与准备上传时声明的长度不一致")
                if target:
                    self.connection.settimeout(600)
                    received = 0
                    with open(target, "wb") as output:
                        while received < length:
                            chunk = self.rfile.read(min(1024 * 1024, length - received))
                            if not chunk:
                                raise ValueError("传输不完整：%d/%d" % (received, length))
                            output.write(chunk)
                            received += len(chunk)
                entry = resource_service.finalize_upload(token)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except OSError:
                self._send(503, {"ok": False, "error": "资源暂时无法保存，请重试"})
                return
            finally:
                resource_service.release_upload(token)
            self._send(200, {"ok": True, "entry": entry})

        def _api_resource_delete(self):
            data = self._json_body()
            if data is None:
                return
            res_id = str(data.get("id") or "").strip()
            try:
                removed = resource_service.delete_card(res_id)
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            except OSError:
                self._send(503, {"ok": False, "error": "资源暂时无法删除"})
                return
            self._send(200, {"ok": True, "removed_files": removed})

        def _api_resource_publish(self):
            if self._json_body() is None:
                return
            ok, note = resource_service.publish()
            self._send(200 if ok else 502, {"ok": ok, "note": note})

        def _api_audio_control(self):
            data = self._json_body()
            if data is None:
                return
            action = str(data.get("action") or "")
            value = data.get("value")
            try:
                result = audio_service.control(action, value)
            except Exception as exc:
                status = getattr(exc, "status", 502)
                message = str(exc) if hasattr(exc, "status") else "音频控制失败"
                self._send(status, {"ok": False, "error": message})
                return
            self._send(200, {"ok": True, **result})

        def _api_audio_music(self):
            data = self._json_body()
            if data is None:
                return
            action = data.get("action")
            if action == "folder" and self._is_remote():
                self._send(403, {"error": "请在音频服务电脑上打开本机存在页来指定文件夹"})
                return
            try:
                result = audio_service.music_control(action, data.get("value"))
            except Exception as exc:
                self._send(getattr(exc, "status", 502), {
                    "error": str(exc) if hasattr(exc, "status") else "音乐控制失败"})
                return
            self._send(200, result)

        def _api_dialogue_message(self):
            if not cfg_bool(_read_local_cfg().get("dialogue_enabled"), True):
                self._send(403, {"error": "AI 对话已由管理员关闭"})
                return
            data = self._json_body(limit=14 * 1024 * 1024)
            if data is None:return
            if "attachments" in data and not isinstance(data["attachments"], list):
                self._send(400, {"error": "附件格式无效"})
                return
            try:
                if data.get("attachments") or data.get("image_generation") is not None:
                    result = audio_service.send_dialogue(data.get("text"), data.get("request_id"), attachments=data.get("attachments"),
                                                         conversation_id=data.get("conversation_id"), image_generation=data.get("image_generation"))
                else:
                    result = audio_service.send_dialogue(data.get("text"), data.get("request_id"))
                self._send(202, result)
            except Exception as exc:
                self._send(getattr(exc, "status", 502), {"error": str(exc) if hasattr(exc, "status") else "对话服务暂不可用"})

        def _api_dialogue_conversation(self):
            if not cfg_bool(_read_local_cfg().get("dialogue_enabled"), True):
                self._send(403, {"error": "AI 对话已由管理员关闭"})
                return
            data = self._json_body()
            if data is None:return
            try:
                result = audio_service.control_dialogue_conversation(
                    data.get("action"), data.get("request_id"), data.get("conversation_id", ""))
                self._send(202, result)
            except Exception as exc:
                self._send(getattr(exc, "status", 502), {"error": str(exc) if hasattr(exc, "status") else "会话服务暂不可用"})

        def _api_audio_play_file(self, query):
            params = urllib.parse.parse_qs(query)
            filename = (params.get("filename") or [""])[0]
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send(400, {"ok": False, "error": "非法的 Content-Length"})
                return
            try:
                # Limit an idle read, not the total duration of a progressing upload.
                self.connection.settimeout(30)
            except OSError:
                pass
            try:
                result = audio_service.upload(self.rfile, length, filename)
            except Exception as exc:
                status = getattr(exc, "status", 502)
                message = str(exc) if hasattr(exc, "status") else "音频文件转发失败"
                self._send(status, {"ok": False, "error": message})
                return
            self._send(200, {"ok": True, **result})

        def _api_audio_firmware(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                self.connection.settimeout(30)
                result = audio_service.upload_firmware(self.rfile, length)
                self._send(202, {"ok": True, **result})
            except ValueError:
                self._send(400, {"ok": False, "error": "非法文件长度"})
            except Exception as exc:
                self._send(getattr(exc, "status", 502), {"ok": False, "error":
                    str(exc) if hasattr(exc, "status") else "固件上传失败"})

        def _api_flitime(self, path, query, method):
            if flitime_service is None:
                self._send(503, {"ok": False, "error": "Flitime 本机服务未启用"})
                return
            routes = {
                "/api/flitime/device": {"GET", "POST"},
                "/api/flitime/time": {"POST"},
                "/api/flitime/weather": {"GET", "POST"},
                "/api/flitime/weather/days": {"GET"},
                "/api/flitime/oracle": {"GET", "POST"},
                "/api/flitime/firmware": {"POST"},
            }
            if method not in routes.get(path, ()):
                self._send(404, {"error": "not found"})
                return
            try:
                params = urllib.parse.parse_qs(query, max_num_fields=5)
                if method == "GET":
                    if path == "/api/flitime/device":
                        result = flitime_service.status()
                    elif path == "/api/flitime/weather":
                        result = flitime_service.current_weather()
                    elif path == "/api/flitime/weather/days":
                        result = flitime_service.weather_days_view()
                    else:
                        before = params.get("before", [""])[0]
                        if before and not re.fullmatch(r"[0-9]{1,6}", before):
                            raise FlitimeError("卦象分页位置无效", 400)
                        result = flitime_service.oracle_archive(int(before) if before else None)
                elif path == "/api/flitime/firmware":
                    lengths = self.headers.get_all("Content-Length", [])
                    if (self.headers.get("Content-Type") != "application/octet-stream" or len(lengths) != 1
                            or not re.fullmatch(r"[0-9]{1,8}", lengths[0]) or self.headers.get("Transfer-Encoding")):
                        raise FlitimeError("请选择 Flitime 应用固件文件", 400)
                    self.connection.settimeout(30)
                    result = flitime_service.upload_firmware(params.get("host", [""])[0], self.rfile, int(lengths[0]))
                else:
                    data = self._json_body(limit=1024)
                    if data is None:
                        return
                    target = data.get("host")
                    if path == "/api/flitime/device":
                        result = flitime_service.configure(target)
                    elif path == "/api/flitime/time":
                        result = flitime_service.sync_time(target, data.get("direction"))
                    elif path == "/api/flitime/weather":
                        result = flitime_service.push_weather(target, automatic=data.get("automatic") is True)
                    else:
                        result = flitime_service.sync_oracle(target)
                self._send(200, result)
            except FlitimeError as error:
                self._send(error.status, {"ok": False, "error": str(error)})
            except ValueError:
                self._send(400, {"ok": False, "error": "Flitime 请求参数无效"})
            except (OSError, sqlite3.Error):
                self._send(503, {"ok": False, "error": "Flitime 本机服务暂不可用"})

        def _api_sensor_firmware(self):
            try:
                if self.headers.get("Content-Type") != "application/octet-stream":
                    self._send(400, {"ok": False, "error": "请选择应用固件文件"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                self.connection.settimeout(30)
                result = sensor_device_service.upload_firmware(self.rfile, length)
                self._send(200, result)
            except ValueError:
                self._send(400, {"ok": False, "error": "非法文件长度"})
            except Exception as exc:
                self._send(getattr(exc, "status", 502), {"ok": False, "error":
                    str(exc) if hasattr(exc, "status") else "感知板固件上传失败"})

        def _api_audio_recording(self, name):
            connection = None
            response_started = False
            try:
                connection, response = audio_service.open_recording(name)
                length = int(response.getheader("Content-Length") or 0)
                if length <= 0 or length > 64 * 1024 * 1024:
                    raise ValueError("录音文件大小异常")
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(length))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                response_started = True
                remaining = length
                while remaining:
                    chunk = response.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass
            except Exception as exc:
                if not response_started and not self.wfile.closed:
                    status = getattr(exc, "status", 502)
                    message = str(exc) if hasattr(exc, "status") else "录音文件读取失败"
                    self._send(status, {"ok": False, "error": message})
            finally:
                if connection is not None:
                    connection.close()

        def _api_visits(self):
            data = self._fetch_worker_json("/visits")
            if data is not None:
                self._send(200, data)

        def _api_admin_config_set(self):
            data = self._json_body()
            if data is None:
                return
            updates = {}
            if "model" in data:
                model = (data.get("model") or "").strip()
                if model:
                    updates["model"] = model
                    updates["base_url"] = base_url_for_model(
                        model, _read_local_cfg().get("base_url") or "https://api.deepseek.com"
                    )
            if "chat_enabled" in data:
                updates["chat_enabled"] = cfg_bool(data["chat_enabled"], True)
            if "quick_links" in data and isinstance(data["quick_links"], list):
                links = []
                for item in data["quick_links"][:50]:
                    if isinstance(item, dict) and item.get("name") and item.get("url"):
                        url = str(item["url"]).strip()
                        if not url.startswith(("http://", "https://")):
                            continue
                        links.append({
                            "name": str(item["name"])[:60],
                            "url": url[:300],
                        })
                updates["quick_links"] = links
            if "reflections" in data:
                if not isinstance(data["reflections"], list):
                    self._send(400, {"ok": False, "error": "随笔必须是句子列表"})
                    return
                updates["reflections"] = normalize_reflections(data["reflections"])
            ai_config_save(updates)
            cfg = _read_local_cfg()
            sync_ok = True
            sync_note = ""
            public_updates = {}
            if "chat_enabled" in updates:
                public_updates["chat_enabled"] = cfg_bool(updates["chat_enabled"], True)
            if "reflections" in updates:
                public_updates["reflections"] = updates["reflections"]
            if public_updates:
                sync_ok, sync_note = sync_public_config(public_updates)
            self._send(200, {
                "ok": True,
                "model": cfg.get("model") or "",
                "chat_enabled": cfg_bool(cfg.get("chat_enabled"), True),
                "quick_links": cfg.get("quick_links") or [],
                "reflections": normalize_reflections(cfg.get("reflections") or []),
                "public_sync": sync_ok,
                "public_sync_note": sync_note,
            })



    return Handler
