"""资源管理与发布：上传文件、维护 manifest、git 提交推送。

设计要点：
- manifest.json（docs/resources/manifest.json）是上传资源的唯一数据源，
  公网页面按栏目动态渲染卡片；
- 卡片 = 稳定 id，重复上传 = 追加版本（新版本插最前，默认展示最新）；
- 文件存 docs/resources/files/<id>/，历史版本文件保留；
- 发布仅提交 docs/resources，推送前检查全部待推送提交的范围；
- 上传走两段式：prepare（元数据 JSON，返回一次性 token）→
  upload（原始字节流，按 token 定位临时文件），由 HTTP 层流式写盘。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time

ALLOWED_EXTENSIONS = (".zip", ".gz", ".tgz", ".bin", ".pdf", ".3mf", ".stl",
                      ".step", ".stp", ".json", ".md", ".txt", ".tar")
GROUPS = ("firefly", "naturecraft", "flitfancy")
MAX_FILE_BYTES = 500 * 1024 * 1024
TOKEN_TTL_SECONDS = 900
MANIFEST_NAME = "manifest.json"
FILES_DIR = "files"


def sanitize_filename(name):
    """清洗文件名：只保留字母数字/点/横线/下划线，防路径穿越。"""
    s = str(name or "").strip()
    s = os.path.basename(s.replace("\\", "/"))
    s = re.sub(r"[^A-Za-z0-9._\-]+", "_", s).strip("._")
    return s[:120]


def _slugify(title):
    runs = re.findall(r"[A-Za-z0-9]+", str(title or ""))
    slug = "-".join(r.lower() for r in runs)[:40]
    return slug or ""


class ResourceService:
    """上传资源的落盘、manifest 维护与 git 发布。"""

    def __init__(self, docs_root, now_iso, log_line=None):
        self.docs_root = docs_root
        self.resources_root = os.path.join(docs_root, "resources")
        self.files_root = os.path.join(self.resources_root, FILES_DIR)
        self.manifest_path = os.path.join(self.resources_root, MANIFEST_NAME)
        self.repo_root = os.path.dirname(docs_root)
        self._now_iso = now_iso
        self._log_line = log_line
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._pending = {}   # token -> {"meta":…, "tmp":…, "expires":…}

    # ---------- manifest ----------
    def load_manifest(self):
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list) or any(not isinstance(entry, dict) for entry in data):
                raise ValueError("resource manifest must contain a list of cards")
            return data
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise OSError("资源清单读取失败，已保留原文件") from None

    def _save_manifest(self, entries):
        os.makedirs(self.resources_root, exist_ok=True)
        tmp = self.manifest_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(entries, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.manifest_path)
        finally:
            if os.path.exists(tmp):
                self._remove_temporary(tmp)

    def list_resources(self):
        with self._lock:
            entries = self.load_manifest()
        for entry in entries:
            for v in entry.get("versions", []):
                rel = v.get("file")
                if rel:
                    p = os.path.join(self.resources_root, rel.replace("/", os.sep))
                    v["exists"] = os.path.isfile(p)
        return entries

    def update_card(self, meta):
        """修改既有卡片文字；明确的空字符串可清空简介/详情，不创建版本。"""
        if not isinstance(meta, dict) or not isinstance(meta.get("id"), str):
            raise ValueError("请选择要编辑的资源")
        res_id = meta["id"].strip()
        if not res_id or len(res_id) > 120:
            raise ValueError("请选择要编辑的资源")
        updates = {}
        for field, limit in (("title", 120), ("desc", 400), ("details", 6000), ("group", 32)):
            if field not in meta:
                continue
            if not isinstance(meta[field], str):
                raise ValueError("资源信息必须是文字")
            value = meta[field].strip()
            if len(value) > limit:
                raise ValueError("资源信息过长")
            updates[field] = value
        if not updates:
            raise ValueError("请填写要修改的资源信息")
        if "title" in updates and not updates["title"]:
            raise ValueError("资源标题不能为空")
        if "group" in updates:
            updates["group"] = updates["group"].lower()
            if updates["group"] not in GROUPS:
                raise ValueError("请选择有效的资源栏目")
        with self._lock:
            entries = self.load_manifest()
            card = next((entry for entry in entries if entry.get("id") == res_id), None)
            if card is None:
                raise LookupError("要编辑的资源不存在")
            card.update(updates)
            self._save_manifest(entries)
        return dict(card)

    # ---------- 上传两段式 ----------
    def begin_upload(self, meta):
        """校验元数据，登记一次性上传令牌，返回 token 与元信息。"""
        group = str(meta.get("group") or "").strip().lower()
        if group not in GROUPS:
            raise ValueError("未知栏目：group 必须是 " + "/".join(GROUPS))
        title = str(meta.get("title") or "").strip()[:120]
        res_id = str(meta.get("id") or "").strip()
        filename = sanitize_filename(meta.get("filename"))
        size = int(meta.get("size") or 0)
        if size < 0 or size > MAX_FILE_BYTES:
            raise ValueError("文件大小超出限制（最大 500MB）")
        if size > 0 and not filename:
            raise ValueError("上传文件时必须提供文件名")
        desc = str(meta.get("desc") or "").strip()[:400]
        details = str(meta.get("details") or "").strip()[:6000]
        label = str(meta.get("label") or "").strip()[:60]
        note = str(meta.get("note") or "").strip()[:400]

        with self._lock:
            entries = self.load_manifest()
            now = time.time()
            for key, slot in list(self._pending.items()):
                if not slot["receiving"] and slot["expires"] < now:
                    self._discard_pending(key)
            new_card = not res_id
            if res_id:
                card = next((e for e in entries if e.get("id") == res_id), None)
                if card is None:
                    raise ValueError("资源不存在：%s" % res_id)
                if group != card.get("group"):
                    raise ValueError("栏目与已有卡片不一致")
            else:
                if not title and not filename:
                    raise ValueError("新建资源至少需要标题或文件")
                base = "res-" + (_slugify(title) or time.strftime("%Y%m%d-%H%M%S"))
                occupied = {entry.get("id") for entry in entries}
                occupied.update(slot["meta"]["id"] for slot in self._pending.values())
                res_id = base
                n = 2
                while res_id in occupied:
                    res_id = base + "-" + str(n)
                    n += 1
                if not title:
                    title = filename or ("资源 " + res_id)
            token = secrets.token_urlsafe(24)
            tmp = ""
            if size > 0:
                os.makedirs(self.files_root, exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix="up-", suffix=".bin")
                os.close(fd)
            self._pending[token] = {
                "meta": {"id": res_id, "group": group, "title": title,
                         "desc": desc, "details": details, "label": label,
                         "note": note, "filename": filename, "size": size},
                "tmp": tmp, "expires": now + TOKEN_TTL_SECONDS,
                "new_card": new_card, "receiving": False,
            }
            return {"token": token, "id": res_id, "group": group, "title": title}

    def upload_target(self, token):
        """Reserve the upload until the HTTP request finalizes it or releases it for retry."""
        with self._lock:
            slot = self._pending.get(token)
            if not slot or slot["expires"] < time.time():
                raise ValueError("上传令牌无效或已过期")
            if slot["receiving"]:
                raise ValueError("这个资源正在上传")
            slot["receiving"] = True
            return slot["tmp"] or None, slot["meta"]

    def release_upload(self, token):
        with self._lock:
            slot = self._pending.get(token)
            if slot:
                slot["receiving"] = False

    def finalize_upload(self, token):
        with self._lock:
            slot = self._pending.get(token)
            if not slot or (not slot["receiving"] and slot["expires"] < time.time()):
                raise ValueError("上传令牌无效或已过期")
            meta, tmp = slot["meta"], slot["tmp"]
            if tmp and os.path.getsize(tmp) != meta["size"]:
                raise ValueError("上传文件长度与准备上传时声明的长度不一致")
            res_id = meta["id"]
            entries = self.load_manifest()
            card = next((entry for entry in entries if entry.get("id") == res_id), None)
            if slot["new_card"]:
                if card is not None:
                    raise ValueError("资源 ID 已被使用，请重新准备上传")
                card = {"id": res_id, "group": meta["group"], "title": meta["title"],
                        "desc": "", "details": "", "versions": []}
                entries.insert(0, card)
            elif card is None:
                raise ValueError("要追加版本的资源已不存在")
            version = {"date": self._now_iso(), "label": meta["label"],
                       "note": meta["note"], "file": None, "sha256": None,
                       "size": 0}
            destination = None
            try:
                if tmp:
                    folder = os.path.join(self.files_root, res_id)
                    os.makedirs(folder, exist_ok=True)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    digest = hashlib.sha256()
                    # Exclusive creation also protects files left by a previous save attempt.
                    with open(tmp, "rb") as source, tempfile.NamedTemporaryFile(
                        dir=folder, prefix=stamp + "-", suffix="-" + meta["filename"],
                        delete=False,
                    ) as output:
                        destination = output.name
                        for chunk in iter(lambda: source.read(1 << 20), b""):
                            output.write(chunk)
                            digest.update(chunk)
                    version.update(file=f"{FILES_DIR}/{res_id}/{os.path.basename(destination)}",
                                   sha256=digest.hexdigest(), size=meta["size"])
                card.setdefault("versions", []).insert(0, version)
                for field in ("desc", "details"):
                    if meta[field]:
                        card[field] = meta[field]
                self._save_manifest(entries)
            except Exception:
                if destination is not None:
                    self._remove_temporary(destination)
                raise
            self._discard_pending(token)
            return dict(card, latest=version)

    @staticmethod
    def _remove_temporary(path):
        try:
            os.remove(path)
        except OSError:
            pass

    def _discard_pending(self, token):
        slot = self._pending.pop(token)
        if slot["tmp"]:
            self._remove_temporary(slot["tmp"])

    def delete_card(self, res_id):
        with self._lock:
            entries = self.load_manifest()
            card = next((e for e in entries if e.get("id") == res_id), None)
            if card is None:
                raise ValueError("资源不存在：%s" % res_id)
            removed = 0
            for v in card.get("versions", []):
                rel = v.get("file")
                if rel:
                    p = os.path.join(self.resources_root, rel.replace("/", os.sep))
                    if os.path.isfile(p):
                        os.remove(p)
                        removed += 1
            self._save_manifest([e for e in entries if e.get("id") != res_id])
            try:
                os.rmdir(os.path.join(self.files_root, res_id))  # 仅当目录为空时成功
            except OSError:
                pass
        return removed

    # ---------- 发布 ----------
    def _current_branch(self):
        r = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=self.repo_root, capture_output=True, text=True,
            timeout=30, encoding="utf-8", errors="replace",
        )
        branch = r.stdout.strip() if r.returncode == 0 else ""
        return branch if branch != "HEAD" else ""

    def publish(self):
        def run(args, timeout=180):
            return subprocess.run(
                ["git"] + args, cwd=self.repo_root, capture_output=True,
                text=True, timeout=timeout, encoding="utf-8",
                errors="replace",
            )

        def publication_error(base, head):
            if run(["merge-base", "--is-ancestor", base, head]).returncode != 0:
                return "本地分支与远端不一致，请先完成代码同步；资源修改已保留"
            history = run(["rev-list", "--parents", base + ".." + head])
            if history.returncode != 0:
                return "无法检查待发布提交，资源修改已保留"
            for row in history.stdout.splitlines():
                commits = row.split()
                if len(commits) != 2:
                    return "待推送历史包含合并提交，请先完成代码发布；资源修改已保留"
                files = run(["diff-tree", "--no-commit-id", "--name-only", "--no-renames",
                             "-r", "-z", commits[0]])
                if files.returncode != 0:
                    return "无法检查待发布文件，资源修改已保留"
                if any(not path.startswith("docs/resources/") for path in files.stdout.split("\0") if path):
                    return "存在尚未推送的其他代码提交，请先完成代码发布；资源修改已保留"
            return ""

        with self._publish_lock:
            branch = self._current_branch()
            if not branch:
                return False, "当前不在可发布分支，资源修改已保留"
            remote_ref = "refs/remotes/origin/" + branch
            fetched = run(["fetch", "--no-tags", "origin",
                           "refs/heads/" + branch + ":" + remote_ref])
            if fetched.returncode != 0:
                return False, "无法读取远端分支，资源修改已保留，请稍后重试发布"
            base = run(["rev-parse", "--verify", remote_ref]).stdout.strip()
            before = run(["rev-parse", "--verify", "HEAD"]).stdout.strip()
            if not base or not before:
                return False, "无法确认发布版本，资源修改已保留"
            error = publication_error(base, before)
            if error:
                return False, error
            note_parts = []
            with self._lock:
                if self._current_branch() != branch or run(["rev-parse", "HEAD"]).stdout.strip() != before:
                    return False, "发布期间代码版本已变化，请稍后重试发布"
                added = run(["add", "--", "docs/resources"])
                if added.returncode != 0:
                    return False, "git add 失败：" + (added.stderr or "").strip()
                status = run(["status", "--porcelain", "--", "docs/resources"])
                if status.returncode != 0:
                    return False, "无法确认资源变更，资源修改已保留"
                if status.stdout.strip():
                    # --only commits these paths while preserving unrelated staged entries.
                    c = run(["commit", "--only", "-m", "docs: update published resources",
                             "--", "docs/resources"])
                    if c.returncode != 0:
                        return False, "git commit 失败：" + (c.stderr or "").strip()
                    note_parts.append("本地已提交")
                else:
                    note_parts.append("无新变更")
                head = run(["rev-parse", "--verify", "HEAD"]).stdout.strip()
                if not head or self._current_branch() != branch:
                    return False, "发布期间代码版本已变化，请检查本地资源提交后重试"
                error = publication_error(base, head)
                if error:
                    return False, error
            # Pin the checked revision so later local commits cannot enter this push.
            push = run(["push", "origin", head + ":refs/heads/" + branch], timeout=300)
            if push.returncode != 0:
                return False, ("推送失败（本地提交已保留，稍后重试发布即可）："
                               + (push.stderr or "").strip()[-200:])
            note_parts.append("已推送 GitHub，Pages 约 10 分钟生效")
        if self._log_line:
            self._log_line("resources published: " + "；".join(note_parts))
        return True, "；".join(note_parts)
