#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_server.py — dsh-literature HTTP 服务（默认 6260，/lit-api 前缀给 web 插件代理）
契约 contract-v0.2 §4.2/§4.3：鉴权沿用 deepmemory（api-token + Bearer + 拒 Origin + 根 404）；
附件取回用 HMAC 短期签名 token（attachment-signing-key）。
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import literature_upstream as UP
import literature_skill_routes as SKILL_ROUTES  # skill 管理体系路由（v0.2）
import literature_chain_routes as CHAIN_ROUTES  # 认识演进链路由（阶段 3.1）
import literature_job_routes as JOB_ROUTES  # 长任务监控路由（阶段 4.2）
import literature_experiment_routes as EXP_ROUTES  # 实验裁决路由
import literature_skill_search_routes as SKILL_SEARCH_ROUTES  # 技能检索路由（关键词给人/语义给 agent）

from literature_domain import (
    ConflictError,
    DomainError,
    LiteratumStore,
    NotFoundError,
    PermissionDenied,
    install_schema,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LITERATURE_DATA_DIR") or os.path.join(BASE_DIR, "data")  # env 可覆盖，便于测试
ATTACHMENT_DIR = os.path.join(DATA_DIR, "attachments")
DB_PATH = os.path.join(DATA_DIR, "literature.db")
API_TOKEN_FILE = os.environ.get("LITERATURE_API_TOKEN_FILE", os.path.join(DATA_DIR, "api-token"))
SIGNING_KEY_FILE = os.path.join(DATA_DIR, "attachment-signing-key")
PORT = int(os.environ.get("LITERATURE_SERVER_PORT", "6260"))
MAX_BODY_BYTES = int(os.environ.get("LITERATURE_MAX_BODY_BYTES", str(50 * 1024 * 1024)))
ATTACHMENT_TTL_SECONDS = 300  # 5 分钟

# ── skill 受管部署配置（rank 300 = customSkillDirs，项目级 100/200 优先）────
# 目标目录必须由调用方显式配置；部署器不接受隐式全局目标。
SKILLS_MANAGED_DIR = os.environ.get("LITERATURE_SKILLS_DIR", "/www/dsh/skills-managed")
SKILL_DEPLOY_CONFIG = {
    "blob_root": os.path.join(DATA_DIR, "blobs"),
    "projectDir": "/www/dsh",
    "dshHome": os.environ.get("DSH_HOME") or "/www/dsh/home",
    "agentsHome": os.environ.get("DSH_AGENTS_HOME") or "/root/.agents",
    "customSkillDirs": [SKILLS_MANAGED_DIR],
    "targets": {
        # 全局技能：所有工作区可见（DSH 侧无工作区概念，故只有 global 目标）
        "managed-global": {
            "root_dir": SKILLS_MANAGED_DIR,
            "scope": "global",
            "rank": 300,
        },
    },
}

# 插件配置页（设置 → 插件 → 插件配置）schema：与 config_schema.json 同构
CONFIG_SCHEMA = {
    "basic": {
        "description": "基础",
        "type": "object",
        "items": {
            "server_url": {
                "description": "literature 服务地址",
                "hint": "Host 代理已固定 /lit-api，此项仅展示",
                "type": "string",
                "default": f"http://127.0.0.1:{PORT}",
                "readonly": True,
            },
            "default_workspace": {
                "description": "默认工作区",
                "hint": "留空=按调用方会话解析（推荐）。禁止填假工作区字符串；本项仅作展示兜底，服务端不据此写入。",
                "type": "string",
                "default": "",
            },
        },
    },
    "attachment": {
        "description": "附件",
        "type": "object",
        "items": {
            "ttl_seconds": {
                "description": "取回签名有效期（秒）",
                "hint": "附件 URL 短期 token 的有效期，默认 300（5 分钟）",
                "type": "number",
                "default": 300,
            },
            "max_body_bytes": {
                "description": "上传大小上限（字节）",
                "type": "number",
                "default": MAX_BODY_BYTES,
            },
        },
    },
    "search": {
        "description": "检索",
        "type": "object",
        "items": {
            "default_k": {
                "description": "默认返回条数",
                "type": "number",
                "default": 5,
            },
        },
    },
}

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(ATTACHMENT_DIR, exist_ok=True)

_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            _store = LiteratumStore(DB_PATH)
    return _store


def _ensure_token_files():
    if not os.path.exists(API_TOKEN_FILE):
        with open(API_TOKEN_FILE, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32))
    if not os.path.exists(SIGNING_KEY_FILE):
        with open(SIGNING_KEY_FILE, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(32))


def init_db():
    _ensure_token_files()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        install_schema(conn)
        conn.commit()
    finally:
        conn.close()


def _read_token(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _ws_of(handler, qs, body):
    """取 workspace_id：query 优先，body 兜底（只把 ws 放 body 的老调用方仍可用）。"""
    ws = (qs.get("workspace_id", [""])[0] or "").strip()
    if ws:
        return ws
    if isinstance(body, dict):
        return str(body.get("workspace_id") or "").strip()
    return ""


def _libraries_payload(store):
    """P23：GET /v1/literature/libraries 的响应装配（只读）。

    形态固定：`{"libraries": [{"code","display_name","color","sort_order"}], "count": N}`。
    事实源是 DB 的 `libraries` 表（热载）；老库没有该表时回退内置种子里程碑清单，
    保证插件端**永远拿到非空列表**（不会 5xx、不会空数组导致白屏）。
    """
    items = store.library_catalog()
    return {"libraries": items, "count": len(items)}


def _library_upsert_payload(store, body):
    """P23：POST /v1/literature/libraries —— 加/改一个库（**数据操作**，热载生效）。

    body: {"code": "matsci2", "display_name": "材料科学·扩展", "color": "#0e8f84", "sort_order": 80}
    返回: {"library": {code,display_name,color,sort_order}, "created": true|false}
    · 库码格式非法 → DomainError → 400；`bias` 行可改显示名/配色，但 DB 守卫禁止删行/改码。
    """
    item, created = store.upsert_library(
        body.get("code"), display_name=body.get("display_name") or "",
        color=body.get("color") or "", sort_order=body.get("sort_order") or 0)
    return {"library": item, "created": created}


def _evidence_list_payload(store, kid, workspace_id, limit=0, max_chars=0):
    """P18：GET /v1/literature/knowledge/<id>/evidence 的响应装配（只读）。

    形态固定为 {"evidence": [...], "count": N}：
      · count = 本次返回条数（limit=0 不限条数 ⇒ count 即该知识点关联的全部未软删证据数）
      · limit>0 → 最多 N 条；max_chars>0 → 逐条截断 evidence_text
        （截断元数据在每条里的 evidence_text_length / evidence_text_truncated）
    """
    items = store.list_evidence_for_knowledge(
        int(kid), workspace_id=workspace_id,
        limit=(int(limit) if int(limit) > 0 else None),
        max_text_chars=(int(max_chars) if int(max_chars) > 0 else None))
    return {"evidence": items, "count": len(items)}


def _guess_mime(file_name):
    """按扩展名猜 MIME（附件下载 Content-Type）。"""
    ext = os.path.splitext(file_name)[1].lower()
    table = {
        ".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/plain",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
        ".json": "application/json", ".csv": "text/csv", ".html": "text/html",
        ".doc": "application/msword", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xls": "application/vnd.ms-excel", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    return table.get(ext, "application/octet-stream")


def _sign_attachment(file_path, expires):
    key = _read_token(SIGNING_KEY_FILE)
    message = f"{file_path}.{expires}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _verify_attachment(file_path, token, now=None):
    now = now if now is not None else time.time()
    if ".." in file_path or file_path.startswith("/") or "\\" in file_path:
        return False
    try:
        expires_epoch, sig = token.split(".")
        expires_epoch = int(expires_epoch)
    except (ValueError, AttributeError):
        return False
    if expires_epoch < now - 30 or expires_epoch > now + ATTACHMENT_TTL_SECONDS * 2:
        return False
    expected = _sign_attachment(file_path, expires_epoch)
    return hmac.compare_digest(expected, sig)


class Handler(BaseHTTPRequestHandler):
    server_version = "literature/0.2"

    # ---------------------------------------------------------------- helpers

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def _reject_browser_origin(self):
        if self.headers.get("Origin"):
            self._send(403, {"error": "browser origin is not allowed"})
            return True
        token = _read_token(API_TOKEN_FILE)
        if token and self.headers.get("Authorization") != "Bearer " + token:
            self._send(401, {"error": "bearer token required"})
            return True
        return False

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise OverflowError("request body too large")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length))

    def _attachment_url(self, doc_id, workspace_id=""):
        """为文档附件生成带签名的下载 URL（TTL 300s）。无附件返回 {"url": ""}。"""
        doc = get_store().get_document(doc_id, workspace_id=workspace_id)
        if not doc or not doc.get("attachment_path"):
            return {"url": ""}
        import time as _t
        expires = int(_t.time()) + ATTACHMENT_TTL_SECONDS
        sig = _sign_attachment(doc["attachment_path"], expires)
        return {"url": f"/lit-api/v1/literature/attachments/{doc['attachment_path']}?t={expires}.{sig}"}

    def _serve_attachment(self, file_name, token):
        """附件下载：仅凭签名 token（TTL 300s），不经 Bearer——供 window.open 用。
        含路径防逃逸 + MIME 猜测。"""
        if not _verify_attachment(file_name, token):
            return self._send(403, {"error": "invalid or expired attachment token"})
        file_path = os.path.join(ATTACHMENT_DIR, file_name)
        if not os.path.exists(file_path):
            return self._send(404, {"error": "attachment not found"})
        real = os.path.realpath(file_path)
        if not real.startswith(os.path.realpath(ATTACHMENT_DIR) + os.sep):
            return self._send(403, {"error": "invalid attachment path"})
        with open(real, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", _guess_mime(file_name))
        safe = os.path.basename(file_name)
        for bad in ('"', "\\", "\r", "\n"):
            safe = safe.replace(bad, "")
        self.send_header("Content-Disposition", 'inline; filename="' + safe + '"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    def _v2_call(self, fn):
        try:
            return fn()
        except NotFoundError as exc:
            return self._send(404, {"error": str(exc)})
        except PermissionDenied as exc:
            return self._send(403, {"error": str(exc)})
        except ConflictError as exc:
            return self._send(409, {"error": str(exc)})
        except (DomainError, ValueError, OverflowError) as exc:
            return self._send(400, {"error": str(exc)})

    def _handle_error(self, exc):
        msg = str(exc)
        if isinstance(exc, NotFoundError):
            return self._send(404, {"error": msg})
        if isinstance(exc, PermissionDenied):
            return self._send(403, {"error": msg})
        if isinstance(exc, (DomainError, ValueError, OverflowError, sqlite3.IntegrityError)):
            return self._send(400, {"error": msg})
        return self._send(500, {"error": msg})

    # ---------------------------------------------------------------- dispatch

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
            # 附件下载路由：仅凭签名 token（window.open 无法带 Bearer），先于通用鉴权
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "attachments"]:
                return self._serve_attachment(parts[3], qs.get("t", [""])[0])
            if self._reject_browser_origin():
                return
            # skill 路由：必须在鉴权之后。_reject_browser_origin() 同时负责
            # 「拒浏览器 Origin(403)」与「校验 Bearer(401)」，放在它之前等于两者都绕过。
            if SKILL_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 认识演进链路由：同样必须在鉴权之后
            if CHAIN_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 长任务监控路由（同样在鉴权之后）
            if JOB_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 实验裁决路由
            if EXP_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 技能检索（关键词）：给管理界面用
            if SKILL_SEARCH_ROUTES.try_handle(self, self.command, parts, qs):
                return

            # ==== kb 查询路由（单服务合并，deepmemory 上游，H2 kb-server 归入 6260）====
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "kb"] and parts[3] == "browse":
                st, data = UP.upstream("GET", "/v1/memories/libraries")
                if st != 200:
                    return self._send(503 if st == 503 else st, data)
                libs = data.get("libraries", {})
                library = qs.get("library", [""])[0]
                if library and library in libs:
                    libs = {library: libs[library]}
                return self._send(200, {"libraries": libs})
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "kb"] and parts[3] == "constraints":
                # 轨 B（v0.4）：约束=literature 知识 bias（最新契约）+ 未知识化的 deepmemory bias 记忆
                # （N4：知识化记忆不再以记忆形态重复——去重）
                ws = str(qs.get("workspace_id", [""])[0] or "").strip()
                if not ws:
                    return self._send(400, {"error": "workspace_id is required"
                                                     "（服务端不再兜底默认工作区：兜底值不存在→失明，空值→上游返回任意区数据）"})
                k = int(qs.get("k", ["50"])[0])
                store = get_store()
                kn_items, kn_mem_ids = store.kb_bias_constraints(ws, k)
                st, mems = UP.list_memories(ws)
                if st != 200:
                    return self._send(503 if st == 503 else st, {"error": "upstream list failed"})
                bias = [m for m in mems if m.get("library") == "bias" and m.get("id") not in kn_mem_ids]
                bias.sort(key=lambda m: float(m.get("importance") or 0), reverse=True)
                return self._send(200, {"constraints": kn_items + bias[:k], "count": len(kn_items) + len(bias),
                                        "note": "" if bias else "bias 库为空（需存量归类）"})
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "kb"] and parts[3] == "contracts":
                topic = qs.get("topic", [""])[0]
                ws = str(qs.get("workspace_id", [""])[0] or "").strip()
                if not ws:
                    return self._send(400, {"error": "workspace_id is required for kb/contracts"})
                k = int(qs.get("k", ["20"])[0])
                st, mems = UP.list_memories(ws)
                if st != 200:
                    return self._send(503 if st == 503 else st, {"error": "upstream list failed"})
                core = [m for m in mems if m.get("library") == "core"]
                if topic:
                    core = [m for m in core if topic in (m.get("content") or "")]
                core.sort(key=lambda m: float(m.get("importance") or 0), reverse=True)
                return self._send(200, {"contracts": core[:k], "count": len(core)})
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "kb"] and parts[3] == "graph":
                # 上游 /v1/graph/memories 必须带 entity（不带就回空图）——此前没透传 → kb_graph 恒空
                entity = (qs.get("entity", [""])[0] or "").strip()
                path = "/v1/graph/memories"
                if entity:
                    path += "?entity=" + urllib.parse.quote(entity)
                st, data = UP.upstream("GET", path)
                if st != 200:
                    return self._send(503 if st == 503 else st, data)
                return self._send(200, {"graph": data, "entity": entity,
                                        "hint": "" if entity else "传 entity 才能取到该实体的记忆关联"})

            store = get_store()
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "config-schema":
                return self._send(200, {"schema": CONFIG_SCHEMA})
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "config":
                return self._v2_call(lambda: self._send(200, {"config": store.get_settings()}))
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "documents"] and parts[4] == "attachment-url":
                doc_id = int(parts[3])
                return self._v2_call(lambda: self._send(200, self._attachment_url(
                    doc_id, workspace_id=qs.get("workspace_id", [""])[0])))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "documents"]:
                doc_id = int(parts[3])
                return self._v2_call(lambda: self._send(200, {"document": store.get_document(
                    doc_id, include_evidence=True, workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "evidence"]:
                ev_id = int(parts[3])
                return self._v2_call(lambda: self._send(200, {"evidence": store.get_evidence(
                    ev_id, workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "knowledge-browse":
                return self._v2_call(lambda: self._send(200, {"items": store.list_knowledge(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    library=qs.get("library", [None])[0] or None,
                    archived=qs.get("archived", ["false"])[0].lower() == "true",
                    k=int(qs.get("k", ["100"])[0]))}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "archive-count":
                return self._v2_call(lambda: self._send(200, {"count": store.count_memory_archive(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    status=qs.get("status", [None])[0] or None)}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "archive-memories":
                return self._v2_call(lambda: self._send(200, {"items": store.list_memory_archive(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    status=qs.get("status", [None])[0] or None,
                    k=int(qs.get("k", ["200"])[0]))}))
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "categories"] and parts[4] == "subtree":
                return self._v2_call(lambda: self._send(200, store.subtree_of_category(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "categories":
                return self._v2_call(lambda: self._send(200, {"categories": store.list_categories(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    scope=qs.get("scope", [None])[0] or None)}))
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "knowledge"] and parts[4] == "subtree":
                return self._v2_call(lambda: self._send(200, {"items": store.subtree_of_knowledge(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "workspaces":
                return self._v2_call(lambda: self._send(200, {"workspaces": store.list_workspaces()}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "knowledge-count":
                return self._v2_call(lambda: self._send(200, {"count": store.count_knowledge(
                    workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "knowledge"] and parts[3].isdigit():
                kid = int(parts[3])
                return self._v2_call(lambda: self._send(200, {"knowledge": store.get_knowledge_item(
                    kid, workspace_id=qs.get("workspace_id", [""])[0])}))
            if (len(parts) == 5 and parts[:3] == ["v1", "literature", "knowledge"]
                    and parts[3].isdigit() and parts[4] == "evidence"):
                # P18：按知识点列证据（只读；workspace 口径与 graph() 一致，含 bias 全局豁免）
                # ?limit=N（0/缺省=不限） ?max_chars=N（0/缺省=不截断 evidence_text）
                kid = int(parts[3])
                ev_ws = qs.get("workspace_id", [""])[0]
                ev_limit = int(qs.get("limit", ["0"])[0] or 0)
                ev_max = int(qs.get("max_chars", ["0"])[0] or 0)
                return self._v2_call(lambda: self._send(
                    200, _evidence_list_payload(store, kid, ev_ws, ev_limit, ev_max)))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "documents":
                return self._v2_call(lambda: self._send(200, {"documents": store.list_documents(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    q=qs.get("q", [""])[0],
                    read_status=qs.get("read_status", [None])[0] or None,
                    tags=[t for t in qs.get("tags", [""])[0].split(",") if t],
                    include_archived=qs.get("include_archived", ["false"])[0] == "true",
                )}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "libraries":
                # P23：库列表（事实源 = DB libraries 表；热载；老库回退内置种子）
                return self._v2_call(lambda: self._send(200, _libraries_payload(store)))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "graph":
                return self._v2_call(lambda: self._send(200, {"graph": store.graph(
                    workspace_id=qs.get("workspace_id", [""])[0],
                    library=qs.get("library", [None])[0] or None,
                )}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "export"] and parts[3] == "bibtex":
                ids = [int(i) for i in qs.get("ids", [""])[0].split(",") if i]
                return self._v2_call(lambda: self._send(200, {"bibtex": store.export_bibtex(ids, workspace_id=qs.get("workspace_id", [""])[0])}))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._handle_error(exc)

    def do_POST(self):
        try:
            if self._reject_browser_origin():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
            if SKILL_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 长任务监控（POST：建任务 / tick / finish）
            if parts and parts[0] == "v1" and len(parts) >= 3 and parts[2] == "jobs":
                if JOB_ROUTES.try_handle(self, self.command, parts, qs, body=self._read_body()):
                    return
            if parts and parts[0] == "v1" and len(parts) >= 3 and parts[2] == "experiments":
                if EXP_ROUTES.try_handle(self, self.command, parts, qs, body=self._read_body()):
                    return
            if parts and parts[0] == "v1" and len(parts) >= 3 and parts[2] in ("skill-search", "skill-agent"):
                if SKILL_SEARCH_ROUTES.try_handle(self, self.command, parts, qs, body=self._read_body()):
                    return
            store = get_store()

            # 附件上传：multipart/form-data
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "attachments":
                return self._handle_upload(store)

            body = self._read_body()

            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "config":
                return self._v2_call(lambda: self._send(200, {"config": store.set_settings(body)}))
            # ==== kb/query（单服务合并：本地知识 + deepmemory RRF 融合，N3）====
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "kb"] and parts[3] == "query":
                q = str(body.get("query") or "").strip()
                if not q:
                    return self._send(400, {"error": "query is required"})
                k = int(body.get("k") or 5)
                mode = str(body.get("mode") or "auto")
                ws = str(body.get("workspace_id") or "").strip()
                if not ws:
                    return self._send(400, {"error": "workspace_id is required for kb/query"
                                                     "（留空会查到别的区或查不到，故要求显式传入）"})
                lib = body.get("library") or None
                # 本地知识（向量+RRF）——knowledge-only / hybrid
                local_results = []
                if mode != "deepmemory-only":
                    try:
                        local_results = store.search_knowledge(q, k=k * 2, workspace_id=ws, library=lib)
                    except Exception:
                        local_results = []
                # deepmemory 记忆——deepmemory-only / hybrid
                mem_results = []
                if mode != "knowledge-only":
                    payload = {"query": q, "k": k * 2, "include_archived": False, "workspace_id": ws}
                    if lib:
                        payload["library"] = lib
                    st, data = UP.upstream("POST", "/v1/memories/search", payload)
                    if st == 200:
                        mem_results = data.get("results", [])
                # RRF 融合
                RRF_K = 60
                scores, src = {}, {}
                for rank, r in enumerate(mem_results):
                    rid = "mem:" + str(r.get("id"))
                    scores[rid] = scores.get(rid, 0) + 1.0 / (RRF_K + rank + 1)
                    src[rid] = {"kind": "deepmemory", "payload": dict(r)}
                for rank, r in enumerate(local_results):
                    rid = "kn:" + str(r.get("id"))
                    scores[rid] = scores.get(rid, 0) + 1.0 / (RRF_K + rank + 1)
                    src[rid] = {"kind": "literature", "payload": dict(r)}
                ranked = sorted(scores.items(), key=lambda x: -x[1])[:k]
                results = []
                for rid, _ in ranked:
                    it = src[rid]
                    p_ = it["payload"]
                    p_["source"] = it["kind"]
                    results.append(p_)
                # auto：知识量≥50 切纯知识（查询本地 count）
                kn_total = 0
                if mode == "auto":
                    try:
                        kn_total = store.count_knowledge(workspace_id=ws)
                    except Exception:
                        kn_total = 0
                    if kn_total >= 50:
                        results = [r for r in results if r.get("source") == "literature"][:k]
                return self._send(200, {"query": q, "count": len(results), "mode": mode,
                                        "results": results, "knowledge_count": kn_total})
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "categories":
                return self._v2_call(lambda: self._send(200, {"category": store.create_category(body)}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "documents":
                return self._v2_call(lambda: self._send(200, {"document": store.create_document(body)}))
            # P5：把已有的**一条** evidence 挂到**多个**知识点上。
            # knowledge_ids 接受列表或单 id；knowledge_id 是单 id 的兼容写法。
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "evidence"] and parts[4] == "sources":
                ids = body.get("knowledge_ids")
                if ids is None:
                    ids = body.get("knowledge_id")
                return self._v2_call(lambda: self._send(200, store.link_evidence_sources(
                    int(parts[3]), ids, workspace_id=str(body.get("workspace_id") or ""))))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "evidence":
                def _create_evidence():
                    # P5：create_evidence 同 claim 幂等复用；reused/stance_* 是非表列元信息，摘出后返回
                    ev = store.create_evidence(body)
                    meta = {"reused": bool(ev.pop("reused", False)),
                            "stance_conflict": bool(ev.pop("stance_conflict", False)),
                            "stance_requested": ev.pop("stance_requested", None)}
                    return self._send(200, {"evidence": ev, **meta})
                return self._v2_call(_create_evidence)
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "archive-ingest":
                mems = body.get("memories") or []
                return self._v2_call(lambda: self._send(200, {"ingested": store.ingest_memory_archive(mems)}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "archive-library":
                lib = str(body.get("library") or "").strip()
                if lib not in store.library_codes():   # P23：运行期热载（DB libraries 表）
                    return self._send(400, {"error": f"invalid library: {lib}"})
                return self._v2_call(lambda: self._send(200, {
                    "archived": lib, "count": store.archive_knowledge_library(
                        lib, workspace_id=str(body.get("workspace_id") or ""),
                        reason=str(body.get("reason") or ""))}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "kb-search":
                q = str(body.get("query") or "").strip()
                if not q:
                    return self._send(400, {"error": "query is required"})
                return self._v2_call(lambda: self._send(200, {"results": store.search_knowledge(
                    q, k=int(body.get("k") or 10),
                    workspace_id=str(body.get("workspace_id") or ""),
                    library=body.get("library") or None)}))
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "knowledge"] and parts[4] == "use":
                return self._v2_call(lambda: self._send(200, {"used": store.record_knowledge_use(int(parts[3]))}))
            if len(parts) == 5 and parts[:3] == ["v1", "literature", "knowledge"] and parts[4] == "rate":
                return self._v2_call(lambda: self._send(200, {"knowledge": store.update_knowledge_item(
                    int(parts[3]), {"rating": body.get("rating")},
                    workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 6 and parts[:3] == ["v1", "literature", "knowledge"] and parts[5] == "rate":
                return self._v2_call(lambda: self._send(200, {"knowledge": store.update_knowledge_item(
                    int(parts[3]), {"rating": body.get("rating")},
                    workspace_id=qs.get("workspace_id", [""])[0])}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "knowledge"] and parts[3] == "rebuild":
                return self._v2_call(lambda: self._send(200, {"rebuilt": store.rebuild_knowledge_vectors()}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "knowledge":
                return self._v2_call(lambda: self._send(200, {"knowledge": store.create_knowledge_item(body)}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "claims":
                return self._v2_call(lambda: self._send(200, {"claims": store.claims(
                    str(body.get("q") or ""), workspace_id=str(body.get("workspace_id") or ""))}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "libraries":
                # P23：加/改一个库 —— 数据操作，热载生效（无需改代码/迁移/重启）
                return self._v2_call(lambda: self._send(200, _library_upsert_payload(store, body)))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "graph":
                return self._v2_call(lambda: self._send(200, {"graph": store.graph(
                    workspace_id=str(body.get("workspace_id") or ""),
                    library=body.get("library") or None)}))
            if len(parts) == 3 and parts[:2] == ["v1", "literature"] and parts[2] == "dedupe":
                return self._v2_call(lambda: self._send(200, store.dedupe_check(body.get("candidates") or [])))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "import"]:
                if parts[3] == "bibtex":
                    return self._v2_call(lambda: self._send(200, store.import_bibtex(
                        str(body.get("text") or ""), workspace_id=str(body.get("workspace_id") or ""),
                        skip_duplicates=bool(body.get("skip_duplicates", True)))))
                if parts[3] == "doi":
                    return self._v2_call(lambda: self._send(200, {"document": store.import_doi(
                        str(body.get("doi") or ""), workspace_id=str(body.get("workspace_id") or ""))}))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._handle_error(exc)

    def do_PATCH(self):
        try:
            if self._reject_browser_origin():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
            if SKILL_ROUTES.try_handle(self, self.command, parts, qs):
                return
            # 实验裁决 PATCH（改状态 proposed→confirmed/retracted）
            if parts and parts[0] == "v1" and len(parts) >= 3 and parts[2] == "experiments":
                if EXP_ROUTES.try_handle(self, self.command, parts, qs, body=self._read_body()):
                    return
            store = get_store()
            body = self._read_body()
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "categories"]:
                return self._v2_call(lambda: self._send(200, {"category": store.update_category(
                    int(parts[3]), body, workspace_id=_ws_of(self, qs, body))}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "documents"]:
                return self._v2_call(lambda: self._send(200, {"document": store.update_document(
                    int(parts[3]), body, workspace_id=_ws_of(self, qs, body))}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "evidence"]:
                return self._v2_call(lambda: self._send(200, {"evidence": store.update_evidence(
                    int(parts[3]), body, workspace_id=_ws_of(self, qs, body))}))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "knowledge"]:
                return self._v2_call(lambda: self._send(200, {"knowledge": store.update_knowledge_item(
                    int(parts[3]), body, workspace_id=_ws_of(self, qs, body))}))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._handle_error(exc)

    def do_DELETE(self):
        try:
            if self._reject_browser_origin():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
            if SKILL_ROUTES.try_handle(self, self.command, parts, qs):
                return
            store = get_store()
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "categories"]:
                return self._v2_call(lambda: self._send(200, store.soft_delete_category(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "documents"]:
                return self._v2_call(lambda: self._send(200, store.soft_delete_document(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "evidence"]:
                return self._v2_call(lambda: self._send(200, store.soft_delete_evidence(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])))
            if len(parts) == 4 and parts[:3] == ["v1", "literature", "knowledge"]:
                return self._v2_call(lambda: self._send(200, store.soft_delete_knowledge_item(
                    int(parts[3]), workspace_id=qs.get("workspace_id", [""])[0])))
            return self._send(404, {"error": "not found"})
        except Exception as exc:
            return self._handle_error(exc)

    def do_OPTIONS(self):
        self._send(403, {"error": "browser origin is not allowed"})

    # ---------------------------------------------------------------- upload

    def _handle_upload(self, store):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return self._send(400, {"error": "invalid Content-Length"})
        if length <= 0 or length > MAX_BODY_BYTES:
            return self._send(413, {"error": "request body too large or empty"})
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("multipart/form-data"):
            return self._send(400, {"error": "multipart/form-data required"})
        m = None
        for part in content_type.split(";"):
            part = part.strip()
            if part.startswith("boundary="):
                m = part[len("boundary="):].strip('"')
                break
        if not m:
            return self._send(400, {"error": "boundary missing"})
        raw = self.rfile.read(length)
        boundary = ("--" + m).encode("utf-8")
        chunks = raw.split(boundary)
        file_name = ""
        file_data = None
        workspace_id = ""
        for chunk in chunks:
            if b"filename=" in chunk.split(b"\r\n\r\n", 1)[0]:
                head, _, body = chunk.partition(b"\r\n\r\n")
                fm = None
                for line in head.split(b"\r\n"):
                    if b"filename=" in line:
                        fm = line
                        break
                if fm:
                    file_name = fm.decode("utf-8", "ignore").split("filename=")[1].strip('"').split('"')[0]
                    file_data = body.rstrip(b"\r\n")
            elif b'name="workspace_id"' in chunk.split(b"\r\n\r\n", 1)[0]:
                head, _, body = chunk.partition(b"\r\n\r\n")
                workspace_id = body.rstrip(b"\r\n").decode("utf-8", "ignore").strip()
        if not file_name or file_data is None:
            return self._send(400, {"error": "file part missing"})
        safe_name = os.path.basename(file_name)
        import hashlib
        sha = hashlib.sha256(file_data).hexdigest()
        stored = f"{int(time.time())}-{sha[:12]}-{safe_name}"
        stored_path = os.path.join(ATTACHMENT_DIR, stored)
        with open(stored_path, "wb") as fh:
            fh.write(file_data)
        return self._send(200, {
            "attachment_path": stored,
            "attachment_sha256": sha,
            "size": len(file_data),
            "workspace_id": workspace_id,
            "note": "用该 attachment_path/attachment_sha256 创建或更新文献",
        })


def _install_skill_schema_safely():
    """应用 skill 相关迁移（含技能检索索引）。

    修 P0-1：此前 main() 从不调用 ensure_skill_schema，导致 /v1/skills 一律 500。
    失败不能让服务起不来（skill 是可选功能），但必须打印原因，不静默。
    """
    try:
        import literature_skill_schema as SS
        frm, to, applied = SS.ensure_skill_schema(DB_PATH, note="server-startup")
        print("skill schema: %s -> %s (applied=%s)" % (frm, to, applied or "none"), flush=True)
    except Exception as exc:  # noqa: BLE001
        print("WARNING: skill schema 迁移失败（skill 接口将不可用）: %s" % exc, flush=True)


def main():
    init_db()
    _install_skill_schema_safely()
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"literature server listening on {PORT} (db={DB_PATH})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
