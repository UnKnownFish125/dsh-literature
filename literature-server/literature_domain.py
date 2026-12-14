#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_domain.py — dsh-literature 域模型与存储层（独立 sqlite，不依赖 deepmemory）
文献(Document) → 证据(Evidence) → 知识(KnowledgeItem) 派生链 + 概念网络。

契约：contract-v0.2 §4.1 存储 / §4.2 API 语义。全部实体支持软删（deleted_at），
workspace_id 硬过滤（查询默认按 workspace 收窄，联结表经两端推导）。
"""

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import uuid

try:  # 同目录模块（P2：关系受控词表 + 边元数据归一，见 RELATION_VOCAB.md）
    import literature_relation_vocab as relation_vocab
except ImportError:  # 同目录不在 sys.path 时兜底（沿用 literature_relations.py 的做法）
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import literature_relation_vocab as relation_vocab

LIBRARY_SCHEMA_VERSION = 1

# P23：**库列表的事实源是数据库的 `libraries` 表**（热载，见 LiteratumStore.library_catalog）。
# 下面这份种子清单只用于两件事：
#   ① 新建库（install_schema）时播种；② 老库（还没有 libraries 表）的兜底清单。
# display_name/color 沿用插件当前在用的值（含 CSS 主题 token）⇒ render-p4 切到 /libraries 接口后视觉零变化。
# 语义分级（未动）：bias 特殊（全局豁免 / 不可归档 / code 不可删改），其余均为普通可写库、彼此同级。
BIAS_LIBRARY = "bias"
LIBRARY_SEED = (
    {"code": "bias", "display_name": "bias 约束",
     "color": "var(--dsw-alias-state-warn-primary)", "sort_order": 10},
    {"code": "core", "display_name": "core 核心",
     "color": "var(--dsw-alias-brand-primary)", "sort_order": 20},
    {"code": "eco", "display_name": "eco 生态",
     "color": "var(--dsw-alias-state-success-primary)", "sort_order": 30},
    {"code": "project", "display_name": "project 项目",
     "color": "var(--dsw-alias-state-business-primary)", "sort_order": 40},
    {"code": "runtime", "display_name": "runtime 运行",
     "color": "var(--dsw-alias-state-error-primary)", "sort_order": 50},
    {"code": "matsci", "display_name": "材料科学基础通用", "color": "#0e8f84", "sort_order": 60},
    {"code": "maxphase", "display_name": "MAX相金属反应", "color": "#cc3fb0", "sort_order": 70},
)
# 兼容旧引用：仅作「无 libraries 表」时的兜底，运行期一律以 DB 为准（不再靠 import 时常量）
VALID_LIBRARIES = tuple(item["code"] for item in LIBRARY_SEED)

# 库码格式（库内存英文码，避免 URL/参数/SQL 里的中文编码坑）
LIBRARY_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

VALID_TYPES = ("paper", "book", "report", "web")
VALID_STANCES = ("supporting", "contradicting", "contextual")
READ_STATUSES = ("unread", "reading", "intensive", "read")
LIFECYCLE_STATUSES = ("active", "archived")

# ── P5：claim 归一化（写死规则，必须与 literature_evidence_edges.norm_claim 完全一致）──
# 去首尾空白 → 把所有连续空白（含换行/制表）折叠成单个空格 → 整体转小写。
# **标点不处理**、**不做模糊/相似度匹配**（避免把不同主张合并成一条）。
# 与 job 侧的一致性由 tests/test_p5_link_evidence_multilink.py 的抽样比对守住。
_WS_RE = re.compile(r"\s+")


def norm_claim(text):
    """claim 归一化：`strip` → 折叠空白 → 小写。与 literature_evidence_edges.norm_claim 同规则。"""
    return _WS_RE.sub(" ", (text or "").strip()).lower()


def _auto_extract_full_text(conn, doc_id, attachment_name, attach_dir=""):
    """P17：附件落地后自动抽取正文，补 `documents.full_text`（只在为空时补）。

    * 复用 `literature_pdf_text`（pdftotext）——**单一实现来源**，与 CLI 同一函数。
    * 有界参数（页数/字符/超时）避免拖长 PATCH 请求。
    * **任何失败都只往 stderr 记一行提示，绝不抛异常、绝不改其它字段**（向后兼容；
      nightly 的入口条件是 `full_text != ''`，抽不出来就把原因留在服务日志里）。
    返回写入的字符数；未写入（已有正文/抽不动/无能力）返回 None。
    """
    try:
        import literature_pdf_text as PDFTEXT
    except ImportError:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            import literature_pdf_text as PDFTEXT
        except Exception as exc:  # noqa: BLE001
            print("[literature] 附件正文抽取不可用（%s）；full_text 留空，"
                  "可跑 literature_pdf_text.py --write 补" % exc, file=sys.stderr)
            return None
    try:
        res = PDFTEXT.extract_attachment_text(
            attachment_name, attach_dir=attach_dir or PDFTEXT.attachments_dir(PDFTEXT.DB_PATH),
            max_pages=PDFTEXT.ATTACH_HOOK_MAX_PAGES, max_chars=PDFTEXT.ATTACH_HOOK_MAX_CHARS,
            timeout=PDFTEXT.ATTACH_HOOK_TIMEOUT)
        if not res.get("ok"):
            print("[literature] 附件 %s 正文抽取失败：%s（full_text 留空）"
                  % (attachment_name, res.get("error")), file=sys.stderr)
            return None
        text = res.get("text") or ""
        if len(text) < PDFTEXT.MIN_USEFUL_CHARS:
            print("[literature] 附件 %s 疑似扫描版/无文字层（仅 %d 字符），full_text 留空"
                  % (attachment_name, len(text)), file=sys.stderr)
            return None
        cur = conn.execute(
            "UPDATE documents SET full_text=?, updated_at=? WHERE id=? AND deleted_at IS NULL"
            " AND (full_text IS NULL OR full_text='')", (text, _now(), int(doc_id)))
        if cur.rowcount:
            print("[literature] 附件 %s 已自动抽取正文 %d 字符 → documents#%s.full_text"
                  % (attachment_name, len(text), doc_id), file=sys.stderr)
            return len(text)
        return None
    except Exception as exc:  # noqa: BLE001
        print("[literature] 附件正文抽取异常（已忽略，不影响本次写入）：%r" % (exc,), file=sys.stderr)
        return None


class DomainError(Exception):
    pass


class NotFoundError(DomainError):
    pass


class ConflictError(DomainError):
    pass


class PermissionDenied(DomainError):
    pass



def _require_ws(workspace_id, what="operation"):
    """空 workspace 一律拒绝 —— 隔离的 fail-closed 闸。

    历史坑：`if workspace_id:` 让空串等于「不加过滤」，等于任何人都能读全库。
    修法是**不接受空值**，而不是「空值当成全部」。
    """
    ws = str(workspace_id or "").strip()
    if not ws:
        raise DomainError(
            "workspace_id is required for %s（空值会绕过工作区隔离，已被拒绝）" % what)
    return ws

def _now():
    return time.time()


def _json_dumps(value):
    return json.dumps(value or [], ensure_ascii=False)


def _json_loads(value, default=None):
    try:
        return json.loads(value) if value else (default if default is not None else [])
    except (TypeError, ValueError):
        return default if default is not None else []


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL DEFAULT 'paper' CHECK(type IN ('paper','book','report','web')),
  title TEXT NOT NULL DEFAULT '',
  authors_json TEXT NOT NULL DEFAULT '[]',
  year INTEGER,
  journal TEXT NOT NULL DEFAULT '',
  doi TEXT NOT NULL DEFAULT '',
  isbn TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  attachment_path TEXT NOT NULL DEFAULT '',
  attachment_sha256 TEXT NOT NULL DEFAULT '',
  tags_json TEXT NOT NULL DEFAULT '[]',
  read_status TEXT NOT NULL DEFAULT 'unread' CHECK(read_status IN ('unread','reading','intensive','read')),
  lifecycle_status TEXT NOT NULL DEFAULT 'active' CHECK(lifecycle_status IN ('active','archived')),
  deleted_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  workspace_id TEXT NOT NULL DEFAULT '',
  full_text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_documents_ws ON documents(workspace_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_documents_doi ON documents(doi) WHERE doi != '';

CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  claim TEXT NOT NULL DEFAULT '',
  stance TEXT NOT NULL DEFAULT 'contextual' CHECK(stance IN ('supporting','contradicting','contextual')),
  evidence_text TEXT NOT NULL DEFAULT '',
  doc_id INTEGER REFERENCES documents(id),
  chapter_anchor TEXT NOT NULL DEFAULT '',
  page TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0.5,
  note TEXT NOT NULL DEFAULT '',
  zh_content TEXT NOT NULL DEFAULT '',
  deleted_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  workspace_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_evidence_ws ON evidence(workspace_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_evidence_claim ON evidence(claim);

CREATE TABLE IF NOT EXISTS knowledge_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  concept TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  deleted_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  workspace_id TEXT NOT NULL DEFAULT '',
  library TEXT NOT NULL DEFAULT 'runtime',
  archived INTEGER NOT NULL DEFAULT 0,
  source_memory_id INTEGER DEFAULT NULL,
  parent_id INTEGER REFERENCES knowledge_items(id),
  node_depth INTEGER NOT NULL DEFAULT 0,
  node_kind TEXT NOT NULL DEFAULT 'item',
  category_id INTEGER REFERENCES categories(id),
  node_order INTEGER NOT NULL DEFAULT 0,
  annotation TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL DEFAULT 0,
  rating REAL DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_knowledge_ws ON knowledge_items(workspace_id, deleted_at);
-- 工作区派多主题库：列表/计数按 (workspace, library, archived) 过滤，单列索引会退化成扫整个 workspace
CREATE INDEX IF NOT EXISTS idx_knowledge_ws_lib_arch ON knowledge_items(workspace_id, library, archived, deleted_at);
-- bias 是全局共享库（豁免 workspace 过滤），单独给覆盖索引
CREATE INDEX IF NOT EXISTS idx_knowledge_lib_arch ON knowledge_items(library, archived, deleted_at);
CREATE INDEX IF NOT EXISTS idx_knowledge_parent ON knowledge_items(parent_id);
CREATE INDEX IF NOT EXISTS idx_knowledge_cat ON knowledge_items(category_id);

CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  parent_id INTEGER REFERENCES categories(id),
  scope TEXT NOT NULL DEFAULT 'workspace',
  workspace_id TEXT NOT NULL DEFAULT '',
  node_depth INTEGER NOT NULL DEFAULT 0,
  order_index INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  deleted_at REAL
);
CREATE INDEX IF NOT EXISTS idx_cat_ws ON categories(workspace_id, deleted_at);
CREATE INDEX IF NOT EXISTS idx_cat_parent ON categories(parent_id);

-- P23：库列表事实源（热载）。加库 = 往这张表插一行（数据操作），不需要改代码/迁移/重启。
CREATE TABLE IF NOT EXISTS libraries (
  code TEXT PRIMARY KEY,
  display_name TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT '',
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL DEFAULT 0
);
__LIBRARIES_SEED_SQL__

-- bias 是全局行为约束库：允许改显示名/配色，但不允许从库列表里删掉或改码
-- （删掉 bias 行会让存量 bias 知识无法再写入/更新——这是 P23 新增数据面后必须堵的口子）
CREATE TRIGGER IF NOT EXISTS libraries_bias_delete_guard
BEFORE DELETE ON libraries WHEN OLD.code='bias' BEGIN
  SELECT RAISE(ABORT, 'bias library cannot be removed'); END;
CREATE TRIGGER IF NOT EXISTS libraries_bias_rename_guard
BEFORE UPDATE OF code ON libraries WHEN OLD.code='bias' AND NEW.code<>'bias' BEGIN
  SELECT RAISE(ABORT, 'bias library code cannot be renamed'); END;

CREATE TRIGGER IF NOT EXISTS knowledge_library_check_insert
BEFORE INSERT ON knowledge_items BEGIN
  SELECT CASE WHEN NEW.library NOT IN (SELECT code FROM libraries)
    THEN RAISE(ABORT, 'invalid library') END;
END;

CREATE TRIGGER IF NOT EXISTS knowledge_library_check_update
BEFORE UPDATE ON knowledge_items BEGIN
  SELECT CASE WHEN NEW.library NOT IN (SELECT code FROM libraries)
    THEN RAISE(ABORT, 'invalid library') END;
  SELECT CASE WHEN NEW.archived=1 AND NEW.library='bias'
    THEN RAISE(ABORT, 'bias library cannot be archived') END;
END;

CREATE TABLE IF NOT EXISTS knowledge_relations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id INTEGER NOT NULL REFERENCES knowledge_items(id),
  target_id INTEGER NOT NULL REFERENCES knowledge_items(id),
  relation TEXT NOT NULL DEFAULT '',
  workspace_id TEXT NOT NULL DEFAULT '',
  deleted_at REAL,
  updated_at REAL NOT NULL,
  -- P0b：边的元数据列（生产库由 migrations/2026-10-02_relation_metadata.py 迁移补齐，
  -- 此处保证任何新建库/测试库建表即 11 列；未标注的历史边这些列为 NULL）
  -- provenance 语义：similarity|evidence|extracted|cooccur|manual
  -- （存量 306 条 FAISS kNN 近邻边 = 'similarity'，confidence 占位 0.5，无向 → directed 0）
  provenance TEXT,
  confidence REAL,
  directed INTEGER,
  origin_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_krel_ws ON knowledge_relations(workspace_id, deleted_at);

CREATE TABLE IF NOT EXISTS evidence_source (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  evidence_id INTEGER NOT NULL REFERENCES evidence(id),
  knowledge_item_id INTEGER NOT NULL REFERENCES knowledge_items(id),
  workspace_id TEXT NOT NULL DEFAULT '',
  deleted_at REAL
);
CREATE INDEX IF NOT EXISTS idx_esrc_ws ON evidence_source(workspace_id, deleted_at);

CREATE TABLE IF NOT EXISTS memory_archive (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  memory_id INTEGER UNIQUE,          -- deepmemory documents.id（溯源锚点）
  summary TEXT NOT NULL DEFAULT '',  -- 记忆摘要（deepmemory content）
  library TEXT NOT NULL DEFAULT 'runtime',
  scope TEXT NOT NULL DEFAULT '',
  memory_type TEXT NOT NULL DEFAULT '',
  importance REAL NOT NULL DEFAULT 0,
  workspace_id TEXT NOT NULL DEFAULT '',
  source_count INTEGER NOT NULL DEFAULT 0,
  sources_json TEXT NOT NULL DEFAULT '[]',  -- 原始对话（脱敏版，export-archive deliver）
  created_at REAL NOT NULL,          -- deepmemory created_at
  ingested_at REAL NOT NULL,         -- 本库 ingest 时间
  status TEXT NOT NULL DEFAULT 'raw' CHECK(status IN ('raw','staged','processed'))
);
CREATE INDEX IF NOT EXISTS idx_memarch_ws ON memory_archive(workspace_id);
CREATE INDEX IF NOT EXISTS idx_memarch_status ON memory_archive(status);

CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT '',
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS fts_documents (
  title TEXT,
  authors TEXT,
  journal TEXT,
  tags TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS documents_title_fts USING fts5(
  title, authors, journal, tags, tokenize='trigram'
);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(
  claim, evidence_text, tokenize='trigram'
);
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
  concept, summary, tokenize='trigram'
);
"""

# P23：把种子清单注入 SCHEMA —— 新建库建表即播种（INSERT OR IGNORE，重复执行安全），
# 触发器改为 `NOT IN (SELECT code FROM libraries)`，因此**库列表完全由数据决定**。
SCHEMA = SCHEMA.replace("__LIBRARIES_SEED_SQL__", "\n".join(
    "INSERT OR IGNORE INTO libraries (code, display_name, color, sort_order, created_at)"
    " VALUES ('%s','%s','%s',%d,0);" % (item["code"], item["display_name"].replace("'", "''"),
                                        item["color"].replace("'", "''"), item["sort_order"])
    for item in LIBRARY_SEED))


def install_schema(conn):
    conn.executescript(SCHEMA)


def table_columns(conn, table):
    """表的列名集合（PRAGMA table_info，兼容无 row_factory 的连接）。

    用于「元数据列可能尚未迁移」的渐进式读取/写入：库没迁移时自动降级，不报错。
    """
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
    except sqlite3.Error:
        return set()


# ── P23：库列表热载缓存（按 DB 文件路径隔离）────────────────────────────────────────
_LIBRARY_CACHE = {}


def _db_signature(db_path):
    """库文件的「变更指纹」= 主库 + WAL/journal 的 (mtime_ns, size)。

    为什么不用 `PRAGMA data_version`（实测踩过）：它是**每连接**计数器，新连接总是从同一个
    初值开始 ⇒ 服务端「每次请求开一条新连接」的模型下，两个连接读到的值永远相同，
    缓存永远不会失效（新加的库读不到）。文件签名对**任何**提交（含别的进程）都立即变化，
    且本库 journal_mode=delete，主库 mtime 必然更新。
    """
    sig = []
    for suffix in ("", "-wal", "-journal"):
        try:
            st = os.stat(db_path + suffix)
            sig.extend((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.extend((0, 0))
    return tuple(sig)


def invalidate_library_cache(db_path=None):
    """清空库列表缓存（None = 全清）。本进程写 `libraries` 表之后调用（双保险）。"""
    if db_path is None:
        _LIBRARY_CACHE.clear()
    else:
        _LIBRARY_CACHE.pop(os.path.abspath(db_path), None)


class LiteratumStore:
    """literature 域层：所有读写自带 workspace 硬过滤。"""

    def __init__(self, db_path):
        self.db_path = db_path

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ------------------------------------------------------------ settings

    def get_settings(self):
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_settings(self, values):
        now = _now()
        with self._connect() as conn:
            for key, value in (values or {}).items():
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?,?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (str(key), json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value, now),
                )
        return self.get_settings()

    # ------------------------------------------------------------ documents

    def _doc_from_row(self, row, include_evidence=False):
        d = dict(row)
        d["authors"] = _json_loads(d.pop("authors_json", None))
        d["tags"] = _json_loads(d.pop("tags_json", None))
        if include_evidence:
            with self._connect() as conn:
                evs = conn.execute(
                    "SELECT id, claim, stance, evidence_text, doc_id, chapter_anchor, page,"
                    " confidence, note, created_at, updated_at FROM evidence"
                    " WHERE doc_id=? AND deleted_at IS NULL ORDER BY id", (d["id"],),
                ).fetchall()
            d["evidence"] = [dict(e) for e in evs]
        return d

    def create_document(self, payload):
        now = _now()
        title = str(payload.get("title") or "").strip()
        if not title:
            raise DomainError("title is required")
        type_ = payload.get("type") or "paper"
        if type_ not in VALID_TYPES:
            raise DomainError(f"invalid type: {type_}")
        workspace_id = str(payload.get("workspace_id") or "")
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO documents (type, title, authors_json, year, journal, doi, isbn, url,"
                " attachment_path, attachment_sha256, tags_json, read_status, lifecycle_status,"
                " created_at, updated_at, workspace_id, full_text)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    type_, title,
                    _json_dumps(payload.get("authors")),
                    payload.get("year") or None,
                    str(payload.get("journal") or ""),
                    str(payload.get("doi") or "").strip(),
                    str(payload.get("isbn") or "").strip(),
                    str(payload.get("url") or ""),
                    str(payload.get("attachment_path") or ""),
                    str(payload.get("attachment_sha256") or ""),
                    _json_dumps(payload.get("tags")),
                    payload.get("read_status") or "unread",
                    payload.get("lifecycle_status") or "active",
                    now, now, workspace_id,
                    str(payload.get("full_text") or ""),
                ),
            )
            doc_id = cur.lastrowid
            self._fts_document(conn, doc_id, title, payload.get("authors"), payload.get("journal"), payload.get("tags"))
        return self.get_document(doc_id, workspace_id=workspace_id)

    def _fts_document(self, conn, doc_id, title, authors, journal, tags):
        conn.execute(
            "INSERT INTO documents_title_fts (rowid, title, authors, journal, tags) VALUES (?,?,?,?,?)",
            (doc_id, title or "", " ".join(str(a) for a in (authors or [])),
             str(journal or ""), " ".join(str(t) for t in (tags or []))),
        )

    @staticmethod
    def _fts5_safe_query(q):
        """把用户输入转成**绝不触发 FTS5 语法错误**的查询串。

        FTS5 裸查询里 `.`、`-`、`:`、`"`、`*` 等都有语法含义，实测：
          · `10.1016/j.apsusc.2023.157486` → fts5: syntax error near "."
          · `MAX-phase` → no such column: phase      （`-` 被当成 NOT / 列限定）
          · `a:b`       → no such column: a          （`:` 列限定语法）
        做法：**逐词加双引号**（词内 `"` → `""` 转义），空格串联 —— FTS5 里引号内的内容是字面量，
        空格仍是隐式 AND，多词检索语义不变；标点全部退化为普通字符。
        """
        terms = []
        for raw in str(q or "").split():
            term = raw.replace('"', '""')
            if term:
                terms.append('"%s"' % term)
        return " ".join(terms)

    def _search_documents_fts(self, conn, workspace_id, q, include_archived):
        """FTS5 检索（安全查询串）；任何 FTS5 语法/索引异常都退化为 []，绝不上抛成 500。"""
        match = self._fts5_safe_query(q)
        if not match:
            return []
        try:
            return conn.execute(
                "SELECT d.* FROM documents d JOIN documents_title_fts f ON f.rowid=d.id"
                " WHERE d.workspace_id=? AND d.deleted_at IS NULL AND documents_title_fts MATCH ?"
                " AND (? OR d.lifecycle_status='active') ORDER BY d.updated_at DESC LIMIT 200",
                (workspace_id, match, bool(include_archived)),
            ).fetchall()
        except sqlite3.OperationalError:
            return []   # 兜底：FTS 查询语法错误 → 交给 LIKE 路径，不 500

    def _search_documents_like(self, conn, workspace_id, q, include_archived):
        """LIKE 兜底检索：覆盖短查询（trigram <3 字符）、FTS 无命中、以及 **DOI/ISBN 复用查重**。

        `%`/`_`/`\\` 做转义（ESCAPE '\\'），避免用户输入被当成通配符。
        """
        pattern = "%" + (str(q or "").replace("\\", "\\\\")
                         .replace("%", "\\%").replace("_", "\\_")) + "%"
        return conn.execute(
            "SELECT * FROM documents WHERE workspace_id=? AND deleted_at IS NULL"
            " AND (title LIKE ? ESCAPE '\\' OR journal LIKE ? ESCAPE '\\'"
            " OR authors_json LIKE ? ESCAPE '\\' OR tags_json LIKE ? ESCAPE '\\'"
            " OR doi LIKE ? ESCAPE '\\' OR isbn LIKE ? ESCAPE '\\')"
            " AND (? OR lifecycle_status='active') ORDER BY updated_at DESC LIMIT 200",
            (workspace_id, pattern, pattern, pattern, pattern, pattern, pattern,
             bool(include_archived)),
        ).fetchall()

    def list_documents(self, workspace_id="", q="", read_status=None, tags=None, include_archived=False):
        with self._connect() as conn:
            if q and q.strip():
                q = q.strip()
                rows = self._search_documents_fts(conn, workspace_id, q, include_archived)
                if not rows:
                    # 兜底：短查询 / FTS 无命中 / FTS 语法错误（含 DOI 这类带标点的串）
                    rows = self._search_documents_like(conn, workspace_id, q, include_archived)
            else:
                sql = ("SELECT * FROM documents WHERE workspace_id=? AND deleted_at IS NULL"
                       + ("" if include_archived else " AND lifecycle_status='active'"))
                args = [workspace_id]
                if read_status:
                    sql += " AND read_status=?"
                    args.append(read_status)
                if tags:
                    for t in tags:
                        sql += " AND tags_json LIKE ?"
                        args.append(f'%"{t}"%')
                sql += " ORDER BY updated_at DESC LIMIT 200"
                rows = conn.execute(sql, args).fetchall()
        return [self._doc_from_row(r) for r in rows]

    def get_document(self, doc_id, include_evidence=False, workspace_id=""):
        # 读隔离：传 workspace_id 则 WHERE 加 AND workspace_id=?；行不属于该区则视为 NotFound（不泄露）。
        with self._connect() as conn:
            sql = "SELECT * FROM documents WHERE id=? AND deleted_at IS NULL"
            args = [int(doc_id)]
            ws = _require_ws(workspace_id, "get_document")
            sql += " AND workspace_id=?"
            args.append(ws)
            row = conn.execute(sql, args).fetchone()
        if row is None:
            raise NotFoundError(f"document not found: {doc_id}")
        return self._doc_from_row(row, include_evidence=include_evidence)

    def update_document(self, doc_id, changes, workspace_id=""):
        allowed = ("type", "title", "authors", "year", "journal", "doi", "isbn", "url",
                   "attachment_path", "attachment_sha256", "tags", "read_status", "lifecycle_status")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE id=? AND deleted_at IS NULL", (int(doc_id),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"document not found: {doc_id}")
            # 跨区写校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "document write")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace document write not authorized")
            fields = {}
            for key in allowed:
                if key in changes:
                    fields[key] = changes[key]
            if not fields:
                return self.get_document(doc_id, workspace_id=workspace_id)
            if "type" in fields and fields["type"] not in VALID_TYPES:
                raise DomainError(f"invalid type: {fields['type']}")
            if "read_status" in fields and fields["read_status"] not in READ_STATUSES:
                raise DomainError(f"invalid read_status: {fields['read_status']}")
            if "lifecycle_status" in fields and fields["lifecycle_status"] not in LIFECYCLE_STATUSES:
                raise DomainError(f"invalid lifecycle_status: {fields['lifecycle_status']}")
            assignments = []
            vals = []
            for key, value in fields.items():
                if key in ("authors", "tags"):
                    assignments.append(("authors_json" if key == "authors" else "tags_json") + "=?")
                    vals.append(_json_dumps(value))
                else:
                    assignments.append(key + "=?")
                    vals.append(value if value is not None else "")
            assignments.append("updated_at=?")
            vals.append(_now())
            vals.append(int(doc_id))
            conn.execute(f"UPDATE documents SET {', '.join(assignments)} WHERE id=?", vals)
            if "title" in fields or "authors" in fields or "journal" in fields or "tags" in fields:
                conn.execute("DELETE FROM documents_title_fts WHERE rowid=?", (int(doc_id),))
                self._fts_document(conn, int(doc_id), fields.get("title", row["title"]),
                                   fields.get("authors", _json_loads(row["authors_json"])),
                                   fields.get("journal", row["journal"]),
                                   fields.get("tags", _json_loads(row["tags_json"])))
            # P17：附件**变更**时自动抽正文（只补空的 full_text；失败只记日志，不影响本次写入）
            new_attach = str(fields.get("attachment_path") or "")
            if new_attach and new_attach != str(row["attachment_path"] or ""):
                _auto_extract_full_text(
                    conn, int(doc_id), new_attach,
                    attach_dir=os.path.join(os.path.dirname(os.path.abspath(self.db_path)), "attachments"))
        return self.get_document(doc_id, workspace_id=workspace_id)

    def soft_delete_document(self, doc_id, workspace_id=""):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE id=? AND deleted_at IS NULL", (int(doc_id),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"document not found: {doc_id}")
            # 跨区删校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "document delete")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace document delete not authorized")
            cur = conn.execute(
                "UPDATE documents SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (_now(), _now(), int(doc_id)),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"document not found: {doc_id}")
            conn.execute("DELETE FROM documents_title_fts WHERE rowid=?", (int(doc_id),))
        return {"deleted": True, "id": int(doc_id)}

    # ------------------------------------------------------------ evidence

    def _evidence_from_row(self, row):
        return dict(row)

    def _scan_evidence_rows_by_claim(self, conn, claim, workspace_id):
        """在已开连接上按归一化 claim 找出该 workspace 的**全部**存活行（按 id 升序）。

        P9：一次扫描把「同 (claim,stance)」与「同 claim 但立场不同」两类都取出来，
        调用方据此决定复用哪一行、以及是否报告立场分歧。
        不建列、不加索引——claim 归一化只能在 Python 侧算（SQLite 的 lower() 只处理
        ASCII，与 norm_claim 语义不一致）；本库 evidence 量级很小（10^2），全扫可接受。
        """
        target = norm_claim(claim)
        if not target:
            return []
        rows = conn.execute(
            "SELECT * FROM evidence WHERE workspace_id=? AND deleted_at IS NULL ORDER BY id",
            (workspace_id,),
        ).fetchall()
        return [r for r in rows if norm_claim(r["claim"]) == target]

    def _find_evidence_row_by_claim(self, conn, claim, workspace_id, stance=None):
        """复用键 = **(norm_claim, stance)**（P9），命中且 id 最小的行；没有则 None。

        stance=None 表示不限立场（仅诊断/兼容用）。**不要**在写入路径上按 claim-only 命中
        就复用：那会把「同文本、相反立场」的证据静默吸收掉（本库已发生过：#29 contradicting
        被并进 #20，现只在 #20 的 note 里留痕）。
        """
        for row in self._scan_evidence_rows_by_claim(conn, claim, workspace_id):
            if stance is None or row["stance"] == stance:
                return row
        return None

    def find_evidence_by_claim(self, claim, workspace_id="", stance=None):
        """只读：`(norm_claim, stance)` 命中的既有行（dict），没有则 None。

        stance 省略时按 claim 找任意立场（诊断用途，**不要**用它做复用判定）。
        """
        with self._connect() as conn:
            row = self._find_evidence_row_by_claim(conn, claim, workspace_id, stance=stance)
        return dict(row) if row is not None else None

    def create_evidence(self, payload):
        """新建 evidence 行；**同 (claim, stance) 幂等复用既有行**（P5 + P9）。

        复用条件：`norm_claim(claim)` 相同 **且 stance 相同** 且 `workspace_id` 相同 且未软删。
        同文本但**立场不同 → 新建独立行**，两个立场都保留（绝不覆盖/吸收相反立场：
        一条 evidence 的语义是 (claim, stance) 对，不是 claim 单独）。
        命中则**不新建、不改行**，原样返回既有行，只由调用方追加 evidence_source 关联。

        返回字典额外带三个**非表列**的键（HTTP 层会摘出去，不落库）：
          reused           本轮是否复用了既有行
          stance_requested 本次调用请求的 stance
          stance_conflict  本 workspace 已存在**同文本、不同立场**的行（此时 reused=False，
                           本次请求已作为独立新行落库；信号只做可见性，不拦截写入）
        显式传 `reuse=false` 可退回旧的「每次新建」行为（逃生口，老调用不传即默认复用）。
        """
        claim = str(payload.get("claim") or "").strip()
        if not claim:
            raise DomainError("claim is required")
        stance = payload.get("stance") or "contextual"
        if stance not in VALID_STANCES:
            raise DomainError(f"invalid stance: {stance}")
        doc_id = payload.get("doc_id")
        workspace_id = _require_ws(payload.get("workspace_id"), "create_evidence")
        reuse = payload.get("reuse")
        reuse = True if reuse is None else bool(reuse)
        now = _now()
        with self._connect() as conn:
            if doc_id:
                d = conn.execute(
                    "SELECT id, workspace_id FROM documents WHERE id=? AND deleted_at IS NULL",
                    (int(doc_id),),
                ).fetchone()
                if d is None:
                    raise NotFoundError(f"document not found: {doc_id}")
                if str(d["workspace_id"] or "") != workspace_id:
                    raise PermissionDenied(
                        "cross-workspace evidence: document %s belongs to another workspace" % doc_id)
            same_claim = self._scan_evidence_rows_by_claim(conn, claim, workspace_id)
            same_key = next((r for r in same_claim if r["stance"] == stance), None)
            other_stance = [r for r in same_claim if r["stance"] != stance]
            if reuse and same_key is not None:
                out = dict(same_key)
                out["reused"] = True
                out["stance_requested"] = stance
                out["stance_conflict"] = bool(other_stance)
                return out
            cur = conn.execute(
                "INSERT INTO evidence (claim, stance, evidence_text, doc_id, chapter_anchor, page,"
                " confidence, note, zh_content, created_at, updated_at, workspace_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim, stance, str(payload.get("evidence_text") or ""),
                 int(doc_id) if doc_id else None,
                 str(payload.get("chapter_anchor") or ""), str(payload.get("page") or ""),
                 float(payload.get("confidence") or 0.5), str(payload.get("note") or ""),
                 str(payload.get("zh_content") or ""),
                 now, now, workspace_id),
            )
            ev_id = cur.lastrowid
            conn.execute(
                "INSERT INTO evidence_fts (rowid, claim, evidence_text) VALUES (?,?,?)",
                (ev_id, claim, str(payload.get("evidence_text") or "")),
            )
        created = self.get_evidence(ev_id, workspace_id=workspace_id)
        created["reused"] = False
        created["stance_requested"] = stance
        created["stance_conflict"] = bool(other_stance)
        return created

    def get_evidence(self, ev_id, workspace_id=""):
        # 读隔离：传 workspace_id 则 WHERE 加 AND workspace_id=?；行不属于该区则视为 NotFound（不泄露）。
        with self._connect() as conn:
            sql = "SELECT * FROM evidence WHERE id=? AND deleted_at IS NULL"
            args = [int(ev_id)]
            ws = _require_ws(workspace_id, "get_evidence")
            sql += " AND workspace_id=?"
            args.append(ws)
            row = conn.execute(sql, args).fetchone()
        if row is None:
            raise NotFoundError(f"evidence not found: {ev_id}")
        return self._evidence_from_row(row)

    def update_evidence(self, ev_id, changes, workspace_id=""):
        allowed = ("claim", "stance", "evidence_text", "doc_id", "chapter_anchor",
                   "page", "confidence", "note")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evidence WHERE id=? AND deleted_at IS NULL", (int(ev_id),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"evidence not found: {ev_id}")
            # 跨区写校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "evidence write")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace evidence write not authorized")
            fields = {k: v for k, v in changes.items() if k in allowed}
            if not fields:
                return self.get_evidence(ev_id, workspace_id=workspace_id)
            if "stance" in fields and fields["stance"] not in VALID_STANCES:
                raise DomainError(f"invalid stance: {fields['stance']}")
            assignments = [f"{k}=?" for k in fields] + ["updated_at=?"]
            vals = list(fields.values()) + [_now(), int(ev_id)]
            conn.execute(f"UPDATE evidence SET {', '.join(assignments)} WHERE id=?", vals)
            if "claim" in fields or "evidence_text" in fields:
                conn.execute("DELETE FROM evidence_fts WHERE rowid=?", (int(ev_id),))
                conn.execute(
                    "INSERT INTO evidence_fts (rowid, claim, evidence_text) VALUES (?,?,?)",
                    (int(ev_id), fields.get("claim", row["claim"]),
                     fields.get("evidence_text", row["evidence_text"])),
                )
        return self.get_evidence(ev_id, workspace_id=workspace_id)

    def soft_delete_evidence(self, ev_id, workspace_id=""):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evidence WHERE id=? AND deleted_at IS NULL", (int(ev_id),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"evidence not found: {ev_id}")
            # 跨区删校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "evidence delete")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace evidence delete not authorized")
            cur = conn.execute(
                "UPDATE evidence SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (_now(), _now(), int(ev_id)),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"evidence not found: {ev_id}")
            conn.execute("DELETE FROM evidence_fts WHERE rowid=?", (int(ev_id),))
        return {"deleted": True, "id": int(ev_id)}

    # ------------------------------------------------- evidence ↔ knowledge 多挂接（P5）

    @staticmethod
    def _normalize_id_list(value):
        """把「单 id / 数字字符串 / 'a,b' 逗号串 / 列表」统一成去重后的 int 列表（保序）。

        P5 向后兼容：老调用传单 id（int 或 str）与传列表都能吃；非法值直接报错，
        不静默丢弃（静默丢 id 会让"挂上了"变成假象）。
        """
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            items = list(value)
        elif isinstance(value, str):
            items = [p for p in value.split(",")] if "," in value else [value]
        else:
            items = [value]
        out = []
        for it in items:
            if it is None or (isinstance(it, str) and not it.strip()):
                continue
            try:
                num = int(it)
            except (TypeError, ValueError):
                raise DomainError(f"invalid knowledge id: {it!r}")
            if num not in out:
                out.append(num)
        return out

    @staticmethod
    def _link_evidence_source(conn, evidence_id, knowledge_item_id, workspace_id):
        """幂等挂接一条 (evidence → knowledge_item)。返回 linked | already | relinked。"""
        rows = conn.execute(
            "SELECT id, deleted_at FROM evidence_source WHERE evidence_id=? AND knowledge_item_id=?"
            " AND workspace_id=? ORDER BY id",
            (int(evidence_id), int(knowledge_item_id), workspace_id),
        ).fetchall()
        alive = [r for r in rows if r["deleted_at"] is None]
        if alive:
            return "already"
        if rows:  # 曾被软删：复活既有关联，不产生第二行
            conn.execute("UPDATE evidence_source SET deleted_at=NULL WHERE id=?", (rows[0]["id"],))
            return "relinked"
        conn.execute(
            "INSERT INTO evidence_source (evidence_id, knowledge_item_id, workspace_id, deleted_at)"
            " VALUES (?,?,?,NULL)",
            (int(evidence_id), int(knowledge_item_id), workspace_id),
        )
        return "linked"

    def link_evidence_sources(self, ev_id, knowledge_ids, workspace_id=""):
        """把**一条 evidence** 挂到**多个知识点**上（P5 的核心改造）。

        * `knowledge_ids` 接受单 id / 数字字符串 / 逗号串 / 列表（老的单 id 调用照旧）。
        * **先全量校验、后写入**：任一知识点不存在或不属于同一工作区 → 整体拒绝，
          不会落半截数据。
        * **幂等**：已存活的 (evidence, knowledge) 对只计入 already，不产生重复行；
          被软删过的关联复活（relinked）。
        * **不改 evidence 行本身**（不新建、不改 claim/stance/doc_id）。
        返回：{"evidence_id", "knowledge_ids", "linked", "already", "relinked", "linked_count"}
        """
        ids = self._normalize_id_list(knowledge_ids)
        with self._connect() as conn:
            ev = conn.execute(
                "SELECT * FROM evidence WHERE id=? AND deleted_at IS NULL", (int(ev_id),),
            ).fetchone()
            if ev is None:
                raise NotFoundError(f"evidence not found: {ev_id}")
            if workspace_id and ev["workspace_id"] != workspace_id:
                raise PermissionDenied("cross-workspace evidence write not authorized")
            ws = workspace_id or ev["workspace_id"]
            for kid in ids:  # 校验阶段
                k = conn.execute(
                    "SELECT id, workspace_id FROM knowledge_items WHERE id=? AND deleted_at IS NULL",
                    (kid,),
                ).fetchone()
                if k is None:
                    raise NotFoundError(f"knowledge item not found: {kid}")
                if ws and k["workspace_id"] != ws:
                    raise PermissionDenied(f"cross-workspace knowledge link not authorized: {kid}")
            linked, already, relinked = [], [], []  # 写入阶段
            for kid in ids:
                action = self._link_evidence_source(conn, int(ev_id), kid, ws)
                if action == "linked":
                    linked.append(kid)
                elif action == "relinked":
                    relinked.append(kid)
                else:
                    already.append(kid)
        return {"evidence_id": int(ev_id), "knowledge_ids": ids, "linked": linked,
                "already": already, "relinked": relinked,
                "linked_count": len(linked) + len(relinked)}

    def claims(self, claim, workspace_id=""):
        """同一主张全部证据（support/contradict 聚合）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evidence WHERE workspace_id=? AND deleted_at IS NULL"
                " AND (claim=? OR claim LIKE ?) ORDER BY id",
                (workspace_id, claim, "%" + claim + "%"),
            ).fetchall()
        results = [dict(r) for r in rows]
        return {
            "claim": claim,
            "supporting": [r for r in results if r["stance"] == "supporting"],
            "contradicting": [r for r in results if r["stance"] == "contradicting"],
            "contextual": [r for r in results if r["stance"] == "contextual"],
            "total": len(results),
        }

    # ------------------------------------------------------------ categories (树)

    def create_category(self, payload):
        name = str(payload.get("name") or "").strip()
        if not name:
            raise DomainError("name is required")
        workspace_id = str(payload.get("workspace_id") or "")
        scope = str(payload.get("scope") or "workspace")
        parent_id = payload.get("parent_id")
        now = _now()
        with self._connect() as conn:
            depth = 0
            if parent_id:
                p = conn.execute(
                    "SELECT node_depth, workspace_id FROM categories WHERE id=? AND deleted_at IS NULL",
                    (int(parent_id),)).fetchone()
                if not p:
                    raise DomainError("parent category not found")
                if str(p["workspace_id"] or "") != workspace_id:
                    raise PermissionDenied("cross-workspace category: parent belongs to another workspace")
                depth = p["node_depth"] + 1
            cur = conn.execute(
                "INSERT INTO categories (name, parent_id, scope, workspace_id, node_depth, order_index,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (name, int(parent_id) if parent_id else None, scope, workspace_id, depth,
                 int(payload.get("order_index") or 0), now, now))
        return self.get_category(cur.lastrowid, workspace_id=workspace_id)

    def get_category(self, cid, workspace_id=""):
        # 读隔离：传 workspace_id 则 WHERE 加 AND workspace_id=?；行不属于该区则视为 NotFound（不泄露）。
        with self._connect() as conn:
            sql = "SELECT * FROM categories WHERE id=? AND deleted_at IS NULL"
            args = [int(cid)]
            ws = _require_ws(workspace_id, "get_category")
            sql += " AND workspace_id=?"
            args.append(ws)
            row = conn.execute(sql, args).fetchone()
        if not row:
            raise NotFoundError(f"category not found: {cid}")
        return dict(row)

    def list_categories(self, workspace_id="", scope=None):
        with self._connect() as conn:
            sql = "SELECT * FROM categories WHERE deleted_at IS NULL"
            args = []
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            if scope:
                sql += " AND scope=?"
                args.append(scope)
            sql += " ORDER BY node_depth, order_index, id"
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def update_category(self, cid, changes, workspace_id=""):
        allowed = ("name", "parent_id", "order_index")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id=? AND deleted_at IS NULL", (int(cid),)).fetchone()
            if not row:
                raise NotFoundError(f"category not found: {cid}")
            # 跨区写校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "category write")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace category write not authorized")
            if "parent_id" in changes:
                pid = changes.get("parent_id")
                if pid is not None:
                    pid = int(pid)
                    if pid == int(cid):
                        raise DomainError("category cannot be its own parent")
                    p = conn.execute(
                        "SELECT node_depth, parent_id, workspace_id FROM categories"
                        " WHERE id=? AND deleted_at IS NULL", (pid,)).fetchone()
                    if not p:
                        raise DomainError("parent category not found")
                    if str(p["workspace_id"] or "") != str(row["workspace_id"] or ""):
                        raise PermissionDenied(
                            "cross-workspace category: parent belongs to another workspace")
                    # 祖先环检测：从 pid 向上走，撞到 cid 即成环（有界遍历，防脏数据死循环）
                    cur_p, hops = p["parent_id"], 0
                    while cur_p is not None and hops < 200:
                        if int(cur_p) == int(cid):
                            raise DomainError("category cycle: parent is a descendant of this category")
                        nxt = conn.execute(
                            "SELECT parent_id FROM categories WHERE id=? AND deleted_at IS NULL",
                            (int(cur_p),)).fetchone()
                        if not nxt:
                            break
                        cur_p = nxt["parent_id"]
                        hops += 1
                    depth = p["node_depth"] + 1
                else:
                    depth = 0
                conn.execute("UPDATE categories SET parent_id=?, node_depth=?, updated_at=? WHERE id=?",
                             (pid, depth, _now(), int(cid)))
            fields = {k: v for k, v in changes.items() if k in ("name", "order_index")}
            if fields:
                sets = [f"{k}=?" for k in fields] + ["updated_at=?"]
                conn.execute(f"UPDATE categories SET {', '.join(sets)} WHERE id=?",
                             list(fields.values()) + [_now(), int(cid)])
        return self.get_category(cid, workspace_id=workspace_id)

    def soft_delete_category(self, cid, workspace_id=""):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM categories WHERE id=? AND deleted_at IS NULL", (int(cid),)).fetchone()
            if not row:
                raise NotFoundError(f"category not found: {cid}")
            # 跨区删校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "category delete")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace category delete not authorized")
            cur = conn.execute("UPDATE categories SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                               (_now(), int(cid)))
            if not cur.rowcount:
                raise NotFoundError(f"category not found: {cid}")
            # 子类别/子知识级联软删（仅在所属 workspace 内，避免跨区级联误伤）
            ws = row["workspace_id"]
            conn.execute("UPDATE categories SET deleted_at=? WHERE parent_id=? AND deleted_at IS NULL"
                         " AND workspace_id=?", (_now(), int(cid), ws))
            conn.execute("UPDATE knowledge_items SET deleted_at=? WHERE category_id=? AND deleted_at IS NULL"
                         " AND workspace_id=?", (_now(), int(cid), ws))
        return {"deleted": cid}

    def subtree_of_category(self, cid, workspace_id=""):
        """回收CTE取某类别整棵子树（含自身）。workspace 隔离：需传 workspace_id，锚点必须属于该区。"""
        if not str(workspace_id or "").strip():
            raise DomainError("workspace_id is required (default-isolation)")
        with self._connect() as conn:
            root = conn.execute("SELECT workspace_id, node_depth FROM categories WHERE id=? AND deleted_at IS NULL",
                                (int(cid),)).fetchone()
            if not root:
                raise NotFoundError(f"category not found: {cid}")
            # 锚点必须属于请求区；跨区访问需 ACL（一期默认隔离，跨区尚未授权）
            if root["workspace_id"] != workspace_id:
                raise PermissionDenied("cross-workspace category access not authorized")
            cat_ids = conn.execute(
                "WITH RECURSIVE t AS (SELECT id FROM categories WHERE id=? AND workspace_id=? UNION ALL"
                " SELECT c.id FROM categories c JOIN t ON c.parent_id=t.id AND c.workspace_id=?)"
                " SELECT id FROM t", (int(cid), workspace_id, workspace_id)).fetchall()
            ids = [r["id"] for r in cat_ids]
            if not ids:
                return {"categories": [], "knowledge": []}
            ph = ",".join("?" * len(ids))
            cats = conn.execute(f"SELECT * FROM categories WHERE id IN ({ph}) AND deleted_at IS NULL ORDER BY node_depth,order_index", ids).fetchall()
            know = conn.execute(f"SELECT * FROM knowledge_items WHERE category_id IN ({ph}) AND deleted_at IS NULL ORDER BY node_depth,node_order", ids).fetchall()
        return {"categories": [dict(r) for r in cats], "knowledge": [dict(r) for r in know]}

    def subtree_of_knowledge(self, kid, workspace_id=""):
        """回收CTE取某知识节点整棵子知识树（含自身）。workspace 隔离：需传 workspace_id，锚点必须属于该区。"""
        if not str(workspace_id or "").strip():
            raise DomainError("workspace_id is required (default-isolation)")
        with self._connect() as conn:
            root = conn.execute("SELECT workspace_id, node_depth FROM knowledge_items WHERE id=? AND deleted_at IS NULL",
                                (int(kid),)).fetchone()
            if not root:
                raise NotFoundError(f"knowledge not found: {kid}")
            if root["workspace_id"] != workspace_id:
                raise PermissionDenied("cross-workspace knowledge access not authorized")
            ids = conn.execute(
                "WITH RECURSIVE t AS (SELECT id FROM knowledge_items WHERE id=? AND workspace_id=? UNION ALL"
                " SELECT k.id FROM knowledge_items k JOIN t ON k.parent_id=t.id AND k.workspace_id=?)"
                " SELECT id FROM t", (int(kid), workspace_id, workspace_id)).fetchall()
            kid_ids = [r["id"] for r in ids]
            if not kid_ids:
                return []
            ph = ",".join("?" * len(kid_ids))
            rows = conn.execute(f"SELECT * FROM knowledge_items WHERE id IN ({ph}) AND deleted_at IS NULL ORDER BY node_depth,node_order", kid_ids).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ libraries（P23 热载）
    def library_catalog(self, conn=None):
        """库列表 `[{code, display_name, color, sort_order}]` —— **事实源 = DB 的 libraries 表**。

        热载：按 `PRAGMA data_version` 判缓存失效（其它连接提交任何改动都会变），
        因此往 `libraries` 表插一行后**不需要重启服务**即生效。
        老库（还没有 libraries 表）→ 回退 `LIBRARY_SEED`，不报错。
        """
        if conn is not None:
            return self._library_catalog_on(conn)
        with self._connect() as own:
            return self._library_catalog_on(own)

    def _library_catalog_on(self, conn):
        if not table_columns(conn, "libraries"):
            return [dict(item) for item in LIBRARY_SEED]   # 老库兜底
        key = os.path.abspath(self.db_path)
        sig = _db_signature(self.db_path)
        cache = _LIBRARY_CACHE.get(key)
        if cache is not None and cache["sig"] == sig:
            return [dict(item) for item in cache["catalog"]]
        rows = [dict(r) for r in conn.execute(
            "SELECT code, display_name, color, sort_order FROM libraries"
            " ORDER BY sort_order, code").fetchall()]
        if not rows:
            rows = [dict(item) for item in LIBRARY_SEED]
        _LIBRARY_CACHE[key] = {"sig": sig, "catalog": rows}
        return [dict(item) for item in rows]

    def library_codes(self, conn=None):
        """当前允许的库码元组（热载；写路径的校验就用它）。"""
        return tuple(item["code"] for item in self.library_catalog(conn))

    def upsert_library(self, code, display_name="", color="", sort_order=0):
        """加/改一个库 —— **数据操作**：不改代码、不跑迁移、不重启。

        返回 `(catalog_item, created)`。库码要求 `^[a-z][a-z0-9_]{1,31}$`（库内存英文码）。
        `bias` 行允许改显示名/配色，但 DB 触发器禁止删行/改码（保护既有语义）。
        """
        code = str(code or "").strip().lower()
        if not LIBRARY_CODE_RE.match(code):
            raise DomainError(
                "invalid library code: %r（要求 ^[a-z][a-z0-9_]{1,31}$，库内存英文码）" % code)
        with self._connect() as conn:
            if not table_columns(conn, "libraries"):
                raise DomainError(
                    "libraries table is missing —— 先跑迁移 migrations/*_libraries_table.py")
            exists = conn.execute("SELECT code FROM libraries WHERE code=?", (code,)).fetchone() is not None
            conn.execute(
                "INSERT INTO libraries (code, display_name, color, sort_order, created_at)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(code) DO UPDATE SET display_name=excluded.display_name,"
                " color=excluded.color, sort_order=excluded.sort_order",
                (code, str(display_name or ""), str(color or ""), int(sort_order or 0), _now()))
        invalidate_library_cache(self.db_path)   # 同连接提交 data_version 不变 ⇒ 显式失效
        item = next((x for x in self.library_catalog() if x["code"] == code), None)
        return item, (not exists)

    # ------------------------------------------------------------ knowledge
    def create_knowledge_item(self, payload):
        concept = str(payload.get("concept") or "").strip()
        if not concept:
            raise DomainError("concept is required")
        workspace_id = str(payload.get("workspace_id") or "")
        library = str(payload.get("library") or "runtime")
        archived = int(bool(payload.get("archived")))
        if archived and library == "bias":
            raise DomainError("bias library cannot be archived")
        parent_id = payload.get("parent_id")
        node_kind = str(payload.get("node_kind") or "item")
        if node_kind not in ("item", "root", "theory", "support", "evidence"):
            node_kind = "item"
        category_id = payload.get("category_id")
        node_depth = int(payload.get("node_depth") or 0)
        node_order = int(payload.get("node_order") or 0)
        # parent 存在则自动算 depth+1
        if parent_id:
            with self._connect() as _c:
                _p = _c.execute("SELECT node_depth FROM knowledge_items WHERE id=? AND deleted_at IS NULL",
                                (int(parent_id),)).fetchone()
            if not _p:
                raise DomainError("parent knowledge item not found")
            node_depth = _p["node_depth"] + 1
        now = _now()
        with self._connect() as conn:
            # P23：白名单是**运行期热载**的（DB libraries 表），与 DB 触发器同源；
            # 放在已开连接里判断，不额外开连接、不增加 N+1。
            if library not in self.library_codes(conn):
                raise DomainError(f"invalid library: {library}")
            cur = conn.execute(
                "INSERT INTO knowledge_items (concept, summary, notes, library, archived,"
                " source_memory_id, parent_id, node_depth, node_kind, category_id, node_order,"
                " created_at, updated_at, workspace_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (concept, str(payload.get("summary") or ""), str(payload.get("notes") or ""),
                 library, archived,
                 int(payload["source_memory_id"]) if payload.get("source_memory_id") else None,
                 int(parent_id) if parent_id else None, node_depth, node_kind,
                 int(category_id) if category_id else None, node_order,
                 now, now, workspace_id),
            )
            kid = cur.lastrowid
            conn.execute("INSERT INTO knowledge_fts (rowid, concept, summary) VALUES (?,?,?)",
                         (kid, concept, str(payload.get("summary") or "")))
            # relations: [{source: id|concept, target: id|concept, relation}]
            relations = payload.get("relations") or []
            for rel in relations:
                self._add_relation(conn, kid, rel, workspace_id, now)
            # sources: [evidence.id...]（P5：单 id / 列表都能吃；幂等，不产生重复 evidence_source 行）
            for eid in self._normalize_id_list(payload.get("sources")):
                self._link_evidence_source(conn, eid, kid, workspace_id)
        # 向量化入库（v1.1 第 1 步：knowledge → jina 768 维 → literature 自有 FAISS）
        try:
            self._vectorize_knowledge([kid])
        except Exception:
            pass  # 向量失败不阻断入库（可后续 rebuild 补）
        return self.get_knowledge_item(kid, workspace_id=workspace_id)

    def _vectorize_knowledge(self, kid_ids):
        """为指定 knowledge_items 生成向量并写入 literature 知识 FAISS（去重幂等）。"""
        import literature_vectors as V
        if not kid_ids:
            return 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, concept, summary FROM knowledge_items WHERE deleted_at IS NULL"
                " AND id IN (%s)" % ",".join("?" * len(kid_ids)),
                kid_ids,
            ).fetchall()
        if not rows:
            return 0
        texts = [f"{r['concept']} {r['summary']}".strip() for r in rows]
        vectors = V.embed_texts(texts)
        return V.add_vectors([r["id"] for r in rows], vectors)

    def rebuild_knowledge_vectors(self):
        """全量重建知识向量索引（POST /v1/literature/knowledge/rebuild）。"""
        import literature_vectors as V
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, concept, summary FROM knowledge_items WHERE deleted_at IS NULL"
            ).fetchall()
        if not rows:
            V.rebuild([])
            return 0
        texts = [f"{r['concept']} {r['summary']}".strip() for r in rows]
        ids = [r["id"] for r in rows]
        batch = 64
        vectors = []
        for i in range(0, len(rows), batch):
            vectors.extend(V.embed_texts(texts[i:i + batch]))
        V.rebuild(list(zip(ids, texts)))
        return len(ids)

    def archive_knowledge_library(self, library, workspace_id="", reason=""):
        """归档整个库（active→archived）。bias 拒归档（触发器+服务端双重守卫）。
        workspace 隔离：空 workspace 代表全库会导致跨工作区批量归档，故要求显式 workspace_id。
        跨区归档需授权（ACL 后续），此处默认拒绝空（默认隔离兜底）。"""
        if library == "bias":
            raise DomainError("bias library cannot be archived")
        if not str(workspace_id or "").strip():
            raise DomainError("workspace_id is required to archive a library (default-isolation)")
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE knowledge_items SET archived=1, updated_at=? WHERE deleted_at IS NULL"
                " AND archived=0 AND library=? AND workspace_id=?",
                (now, library, workspace_id))
        return cur.rowcount

    def list_knowledge(self, workspace_id="", library=None, archived=False, k=100):
        """列出 knowledge_items（供 browse/归档枚举）。
        bias 为全局共享：library='bias' 豁免 workspace 过滤（任何工作区可见全部 bias）。"""
        with self._connect() as conn:
            sql = "SELECT * FROM knowledge_items WHERE deleted_at IS NULL"
            args = []
            if workspace_id and library != "bias":
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            if library:
                sql += " AND library=?"
                args.append(library)
            if archived:
                sql += " AND archived=1"
            else:
                sql += " AND archived=0"
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(min(k, 1000))
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def list_workspaces(self):
        """列出全部宿主工作区（含空区，供工作区下拉）。知识计数：非 bias 且未归档（bias 为全局约束，不计入）。"""
        with self._connect() as conn:
            counts = dict(conn.execute(
                "SELECT workspace_id, COUNT(*) AS c FROM knowledge_items"
                " WHERE deleted_at IS NULL AND archived=0 AND library<>'bias' GROUP BY workspace_id").fetchall())
        host_ws = {}
        sessions_map = {}
        try:
            import json as _json
            wf = "/www/dsh/home/storages/workspace.json"
            if os.path.exists(wf):
                d = _json.load(open(wf, encoding="utf-8"))
                tbl = d.get("tables", {}).get("workspaces", {})
                host_ws = {k: (v.get("title") or k) for k, v in tbl.items()}
                # sessionIds：供前端按 props.sessionId 解析当前会话所属工作区（不依赖前端 shell 服务）
                sessions_map = {k: [str(x) for x in (v.get("sessionIds") or [])] for k, v in tbl.items()}
            # 补存在但记录缺失的 work spaces（防 title 空）
            for wid in list(counts):
                host_ws.setdefault(wid, wid)
        except Exception:
            pass
        ids = list(host_ws)
        # 缺失 title 时补 counts 里出现的（尚未入 host 表）
        for wid in counts:
            if wid not in ids:
                ids.append(wid)
        result = []
        for wid in ids:
            result.append({"workspace_id": wid, "knowledge": counts.get(wid, 0),
                           "title": host_ws.get(wid, wid),
                           "session_ids": sessions_map.get(wid, [])})
        # 有知识的优先排序
        result.sort(key=lambda w: (-w["knowledge"], w["title"]))
        return result

    def count_knowledge(self, workspace_id=""):
        """知识条数统计：bias（全局约束）不计入。只算非 bias 知识。"""
        with self._connect() as conn:
            sql = ("SELECT COUNT(*) AS c FROM knowledge_items"
                   " WHERE deleted_at IS NULL AND archived=0 AND library<>'bias'")
            args = []
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            row = conn.execute(sql, args).fetchone()
        return row["c"] if row else 0

    def ingest_memory_archive(self, memories):
        """deepmemory export-archive 结果 → memory_archive 原料归档层（幂等：按 memory_id 去重）。"""
        if not memories:
            return 0
        now = _now()
        added = 0
        with self._connect() as conn:
            for m in memories:
                mid = m.get("id")
                if mid is None:
                    continue
                exists = conn.execute(
                    "SELECT id FROM memory_archive WHERE memory_id=?", (int(mid),)).fetchone()
                if exists:
                    continue
                tags = m.get("tags") or {}
                sources = m.get("sources") or []
                conn.execute(
                    "INSERT INTO memory_archive (memory_id, summary, library, scope, memory_type,"
                    " importance, workspace_id, source_count, sources_json, created_at, ingested_at, status)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (int(mid), str(m.get("summary") or ""), str(tags.get("library") or "runtime"),
                     str(tags.get("scope") or ""), str(tags.get("type") or ""),
                     float(tags.get("importance") or 0), str(m.get("workspace_id") or ""),
                     len(sources), _json_dumps(sources), float(m.get("created_at") or now),
                     now, "raw"),
                )
                added += 1
        return added

    def count_memory_archive(self, workspace_id="", status=None):
        with self._connect() as conn:
            sql = "SELECT COUNT(*) AS c FROM memory_archive WHERE 1=1"
            args = []
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            if status:
                sql += " AND status=?"
                args.append(status)
            row = conn.execute(sql, args).fetchone()
        return row["c"] if row else 0

    def list_memory_archive(self, workspace_id="", status=None, k=200):
        with self._connect() as conn:
            sql = "SELECT * FROM memory_archive WHERE 1=1"
            args = []
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            if status:
                sql += " AND status=?"
                args.append(status)
            sql += " ORDER BY created_at DESC LIMIT ?"
            args.append(min(k, 1000))
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def kb_bias_constraints(self, workspace_id="", k=50):
        """轨 B：bias 全局行为约束（含 source_memory_id——N4 去重用）。
        bias 为 scope='global' 的跨区共享约束（v0.3 裁决 15）：任意工作区均可读，
        用于注入 system prompt 的受控行为前提。空 workspace 即返回全部 bias（全局约束）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, concept, summary, source_memory_id, workspace_id, updated_at"
                " FROM knowledge_items WHERE library='bias' AND deleted_at IS NULL"
                " ORDER BY id ASC LIMIT ?", (k,)).fetchall()
        items = []
        mem_ids = set()
        for r in rows:
            items.append({
                "id": r["id"], "concept": r["concept"], "summary": r["summary"],
                "source_memory_id": r["source_memory_id"], "workspace_id": r["workspace_id"],
                "updated_at": r["updated_at"], "kind": "knowledge",
            })
            if r["source_memory_id"] is not None:
                mem_ids.add(int(r["source_memory_id"]))
        return items, mem_ids


    def search_knowledge(self, query, k=10, workspace_id="", library=None):
        """语义检索 knowledge_items：知识向量 top-k + FTS RRF 融合（v1.1 第 3 步）。"""
        import literature_vectors as V
        vec_hits = V.search(query, k=max(k * 3, k + 10))
        fts_ids = []
        with self._connect() as conn:
            try:
                fts_rows = conn.execute(
                    "SELECT rowid FROM knowledge_fts WHERE knowledge_fts MATCH ? LIMIT ?",
                    (query, k * 4),
                ).fetchall()
                fts_ids = [r["rowid"] for r in fts_rows]
            except Exception:
                pass
        RRF_K = 60
        scores = {}
        for rank, (hid, _) in enumerate(vec_hits):
            scores[hid] = scores.get(hid, 0) + 1.0 / (RRF_K + rank + 1)
        for rank, fid in enumerate(fts_ids):
            scores[fid] = scores.get(fid, 0) + 1.0 / (RRF_K + rank + 1)
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        result_ids = [rid for rid, _ in ranked]
        if not result_ids:
            return []
        with self._connect() as conn:
            placeholders = ",".join("?" * len(result_ids))
            # 冷处理：archived=1 的知识一律不进入检索结果（先过滤，再截断到 k）
            active_ids = {r["id"] for r in conn.execute(
                "SELECT id FROM knowledge_items WHERE deleted_at IS NULL AND archived=0 AND id IN ("
                + placeholders + ")", result_ids).fetchall()}
            result_ids = [rid for rid in result_ids if rid in active_ids][:k]
            if not result_ids:
                return []
            placeholders = ",".join("?" * len(result_ids))
            sql = "SELECT * FROM knowledge_items WHERE deleted_at IS NULL AND id IN (" + placeholders + ")"
            args = list(result_ids)
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            if library:
                sql += " AND library=?"
                args.append(library)
            rows = conn.execute(sql, args).fetchall()
        order = {rid: i for i, rid in enumerate(result_ids)}
        results = []
        for r in rows:
            d = dict(r)
            d["rrf_score"] = scores.get(d["id"], 0)
            results.append(d)
        results.sort(key=lambda x: order.get(x["id"], 999))
        return results

    def _add_relation(self, conn, owner_id, rel, workspace_id, now):
        """写入一条知识关系边（P2：受控词表 + 元数据补齐）。

        签名保持与旧版一致：(conn, owner_id, rel, workspace_id, now)；
        rel = {source, target, relation, confidence?, provenance?, directed?}。

        词表（支持/反驳/细化/依赖/替代/同义，见 literature_relation_vocab.py 与
        RELATION_VOCAB.md）：词表内的视为「断言」→ directed=1；词表外的（如「相关」）
        仍然允许写入（向后兼容，不拒绝）→ directed=0；两者 provenance 缺省皆为
        'extracted'，confidence 取 payload 传入值、缺省 0.6。
        库未迁移（缺元数据列）时退化为旧的 5 列写入，不报错。
        """
        source = rel.get("source")
        target = rel.get("target")
        meta = relation_vocab.relation_metadata(
            rel.get("relation"),
            confidence=rel.get("confidence"),
            provenance=rel.get("provenance"),
            directed=rel.get("directed"),
        )
        # 支持 id 对 或 概念名（concept 引用解析为 id）
        source_id = self._resolve_knowledge_ref(conn, owner_id, source, workspace_id)
        target_id = self._resolve_knowledge_ref(conn, owner_id, target, workspace_id)
        if source_id is None or target_id is None:
            raise DomainError("relation source/target must reference existing knowledge items")
        cols = table_columns(conn, "knowledge_relations")
        if {"provenance", "confidence", "directed"} <= cols:
            conn.execute(
                "INSERT INTO knowledge_relations (source_id, target_id, relation, workspace_id,"
                " provenance, confidence, directed, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (source_id, target_id, meta["relation"], workspace_id,
                 meta["provenance"], meta["confidence"], meta["directed"], now),
            )
        else:  # 未迁移的库：退回旧行为（边仍写入，仅无元数据列可写）
            conn.execute(
                "INSERT INTO knowledge_relations (source_id, target_id, relation, workspace_id, updated_at)"
                " VALUES (?,?,?,?,?)",
                (source_id, target_id, meta["relation"], workspace_id, now),
            )

    def _resolve_knowledge_ref(self, conn, owner_id, ref, workspace_id):
        """ref 为数字 → 直接 id；否则按 concept 名查找。返回 id 或 None。"""
        if ref is None:
            return None
        if isinstance(ref, (int, float)) and not isinstance(ref, bool):
            sql = "SELECT id FROM knowledge_items WHERE id=? AND deleted_at IS NULL"
            args = [int(ref)]
            if workspace_id:
                sql += " AND workspace_id=?"
                args.append(workspace_id)
            row = conn.execute(sql, args).fetchone()
            return row["id"] if row else None
        name = str(ref).strip()
        if not name:
            return None
        row = conn.execute(
            "SELECT id FROM knowledge_items WHERE workspace_id=? AND deleted_at IS NULL AND concept=?",
            (workspace_id, name),
        ).fetchone()
        return row["id"] if row else None

    def get_knowledge_item(self, kid, workspace_id=""):
        # 读隔离：传 workspace_id 则 WHERE 加 AND workspace_id=?；行不属于该区则视为 NotFound（不泄露）。
        with self._connect() as conn:
            sql = "SELECT * FROM knowledge_items WHERE id=? AND deleted_at IS NULL"
            args = [int(kid)]
            ws = _require_ws(workspace_id, "get_knowledge_item")
            sql += " AND workspace_id=?"
            args.append(ws)
            row = conn.execute(sql, args).fetchone()
            if row is None:
                raise NotFoundError(f"knowledge item not found: {kid}")
            # 关系边：P0 迁移后带 provenance/confidence/directed（未迁移的库自动降级）
            rel_cols = table_columns(conn, "knowledge_relations")
            rel_sel = "source_id, target_id, relation" + "".join(
                ", %s" % c for c in ("provenance", "confidence", "directed") if c in rel_cols)
            rels = conn.execute(
                "SELECT %s FROM knowledge_relations"
                " WHERE (source_id=? OR target_id=?) AND deleted_at IS NULL" % rel_sel,
                (int(kid), int(kid)),
            ).fetchall()
            srcs = conn.execute(
                "SELECT evidence_id FROM evidence_source WHERE knowledge_item_id=? AND deleted_at IS NULL",
                (int(kid),),
            ).fetchall()
            concept_map = {
                r["id"]: r["concept"]
                for r in conn.execute("SELECT id, concept FROM knowledge_items WHERE deleted_at IS NULL")
            }
        d = dict(row)
        d["relations"] = [
            dict(
                {"source": concept_map.get(r["source_id"], r["source_id"]),
                 "target": concept_map.get(r["target_id"], r["target_id"]),
                 "source_id": r["source_id"], "target_id": r["target_id"],
                 "relation": r["relation"]},
                **{c: r[c] for c in r.keys() if c in ("provenance", "confidence", "directed")},
            )
            for r in rels
        ]
        d["sources"] = [s["evidence_id"] for s in srcs]
        # P18：`evidence_ids` 是 `sources` 的等价别名（既有 `sources` 一字未动）。
        # 插件预览栏历史上按 `evidence_ids` 找过这个字段，故两个名字都暴露，避免集成歧义。
        d["evidence_ids"] = list(d["sources"])
        return d

    def list_evidence_for_knowledge(self, kid, workspace_id="", limit=None, max_text_chars=None):
        """按知识点列出关联的**未软删** evidence（P18，只读，供插件预览栏逐条展示）。

        · 可见性口径与 graph() **完全一致**：节点需 deleted_at IS NULL；传 workspace_id 时
          条件为 `(workspace_id=? OR library='bias')`（bias 全局豁免）。不可见 → NotFoundError，
          沿用既有「不泄露」口径（不区分「不存在」与「跨区」）。
        · 关联走 evidence_source（未软删）join evidence（未软删）；**不对 evidence 再做 workspace
          过滤** —— 否则条数会与 graph() 返回的 ev_support/ev_context/ev_contradict 对不上。
        · 一次 _connect() 两条 SQL（可见性校验 + 列表），无 N+1。
        · limit>0 截断条数；max_text_chars>0 截断 evidence_text，并给
          evidence_text_length（原长）/ evidence_text_truncated（是否截断）便于前端提示。

        返回 list[dict]：id / claim / evidence_text / stance / confidence / chapter_anchor /
        page / doc_id / note / created_at / updated_at（+ 两个截断元数据字段）。
        """
        kid = int(kid)
        with self._connect() as conn:
            vis_sql = "SELECT id FROM knowledge_items WHERE id=? AND deleted_at IS NULL"
            vis_args = [kid]
            if workspace_id:
                vis_sql += " AND (workspace_id=? OR library='bias')"
                vis_args.append(workspace_id)
            if conn.execute(vis_sql, vis_args).fetchone() is None:
                raise NotFoundError(f"knowledge item not found: {kid}")
            ev_sql = ("SELECT e.id, e.claim, e.evidence_text, e.stance, e.confidence,"
                      " e.chapter_anchor, e.page, e.doc_id, e.note, e.created_at, e.updated_at"
                      " FROM evidence_source es JOIN evidence e ON e.id=es.evidence_id"
                      " WHERE es.knowledge_item_id=? AND es.deleted_at IS NULL AND e.deleted_at IS NULL"
                      " ORDER BY e.id")
            ev_args = [kid]
            if limit is not None and int(limit) > 0:
                ev_sql += " LIMIT ?"
                ev_args.append(int(limit))
            rows = conn.execute(ev_sql, ev_args).fetchall()
        items = []
        for row in rows:
            d = dict(row)
            text = d.get("evidence_text") or ""
            d["evidence_text_length"] = len(text)
            if max_text_chars is not None and int(max_text_chars) > 0 and len(text) > int(max_text_chars):
                d["evidence_text"] = text[:int(max_text_chars)]
                d["evidence_text_truncated"] = True
            else:
                d["evidence_text_truncated"] = False
            items.append(d)
        return items

    def update_knowledge_item(self, kid, changes, workspace_id=""):
        allowed = ("concept", "summary", "notes", "annotation", "use_count", "rating")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM knowledge_items WHERE id=? AND deleted_at IS NULL", (int(kid),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"knowledge item not found: {kid}")
            # 跨区写校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "knowledge write")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace knowledge write not authorized")
            fields = {k: v for k, v in changes.items() if k in allowed}
            workspace_id = row["workspace_id"]
            if fields:
                assignments = [f"{k}=?" for k in fields] + ["updated_at=?"]
                vals = list(fields.values()) + [_now(), int(kid)]
                conn.execute(f"UPDATE knowledge_items SET {', '.join(assignments)} WHERE id=?", vals)
                if "concept" in fields or "summary" in fields:
                    conn.execute("DELETE FROM knowledge_fts WHERE rowid=?", (int(kid),))
                    conn.execute(
                        "INSERT INTO knowledge_fts (rowid, concept, summary) VALUES (?,?,?)",
                        (int(kid), fields.get("concept", row["concept"]),
                         fields.get("summary", row["summary"])),
                    )
            # relations 差量：提供 relations 键则整体替换
            if "relations" in changes:
                now = _now()
                conn.execute(
                    "UPDATE knowledge_relations SET deleted_at=? WHERE source_id=? AND deleted_at IS NULL",
                    (now, int(kid)),
                )
                conn.execute(
                    "UPDATE knowledge_relations SET deleted_at=? WHERE target_id=? AND deleted_at IS NULL",
                    (now, int(kid)),
                )
                for rel in (changes["relations"] or []):
                    self._add_relation(conn, int(kid), rel, workspace_id, now)
            # sources 差量
            if "sources" in changes:
                conn.execute(
                    "UPDATE evidence_source SET deleted_at=? WHERE knowledge_item_id=? AND deleted_at IS NULL",
                    (_now(), int(kid)),
                )
                for eid in (changes["sources"] or []):
                    conn.execute(
                        "INSERT INTO evidence_source (evidence_id, knowledge_item_id, workspace_id, deleted_at)"
                        " VALUES (?,?,?,NULL)",
                        (int(eid), int(kid), workspace_id),
                    )
        return self.get_knowledge_item(kid, workspace_id=workspace_id)

    def record_knowledge_use(self, kid):
        """记录知识被使用一次（use_count+1）。供 agent 引用/展示时调用。"""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE knowledge_items SET use_count=use_count+1, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (_now(), int(kid)))
        return cur.rowcount

    def soft_delete_knowledge_item(self, kid, workspace_id=""):
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM knowledge_items WHERE id=? AND deleted_at IS NULL", (int(kid),),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"knowledge item not found: {kid}")
            # 跨区删校验：传入 workspace_id 必须与资源所属区一致（默认隔离）
            _ws = _require_ws(workspace_id, "knowledge delete")
            if row["workspace_id"] != _ws:
                raise PermissionDenied("cross-workspace knowledge delete not authorized")
            cur = conn.execute(
                "UPDATE knowledge_items SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                (_now(), _now(), int(kid)),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"knowledge item not found: {kid}")
            conn.execute("DELETE FROM knowledge_fts WHERE rowid=?", (int(kid),))
        return {"deleted": True, "id": int(kid)}

    # ------------------------------------------------------------ graph

    def graph(self, workspace_id="", library=None):
        """概念网络：nodes = knowledge_items, edges = knowledge_relations（workspace/library 过滤，library 可选）。
        bias 全局：节点查询豁免 ws（任意工作区 node 恒含全部 bias）。

        P13：节点额外返回价值原料 summary/use_count/rating + 证据立场计数
        ev_support/ev_context/ev_contradict（**只增键**，既有键名与语义不变）。
        仍是同一次 _connect() 里的三条只读 SQL（节点 / 聚合立场计数 / 边），无 N+1。
        """
        with self._connect() as conn:
            node_sql = ("SELECT id, concept, library, summary, use_count, rating"
                        " FROM knowledge_items WHERE deleted_at IS NULL")
            node_args = []
            if workspace_id:
                node_sql += " AND (workspace_id=? OR library='bias')"
                node_args.append(workspace_id)
            if library:
                node_sql += " AND library=?"
                node_args.append(library)
            node_sql += " ORDER BY id"
            nodes = conn.execute(node_sql, node_args).fetchall()
            node_ids = {n["id"] for n in nodes}
            # P13：证据立场计数（第三条 SQL，一次 GROUP BY 聚合；口径与上面的节点过滤完全一致）
            ev_counts = {}
            ev_sql = ("SELECT es.knowledge_item_id AS kid, e.stance AS stance, COUNT(*) AS n"
                      " FROM evidence_source es"
                      " JOIN evidence e ON e.id=es.evidence_id AND e.deleted_at IS NULL"
                      " JOIN knowledge_items ki ON ki.id=es.knowledge_item_id"
                      " WHERE es.deleted_at IS NULL AND ki.deleted_at IS NULL")
            ev_args = []
            if workspace_id:
                ev_sql += " AND (ki.workspace_id=? OR ki.library='bias')"
                ev_args.append(workspace_id)
            if library:
                ev_sql += " AND ki.library=?"
                ev_args.append(library)
            ev_sql += " GROUP BY es.knowledge_item_id, e.stance"
            for row in conn.execute(ev_sql, ev_args).fetchall():
                ev_counts.setdefault(row["kid"], {})[str(row["stance"] or "").strip().lower()] = int(row["n"])
            # 边元数据（P0 迁移后可用；未迁移的库自动降级为不返回这三列）
            edge_cols = table_columns(conn, "knowledge_relations")
            edge_meta = "".join(", r.%s" % c for c in ("provenance", "confidence", "directed")
                                if c in edge_cols)
            edge_sql = ("SELECT r.source_id, r.target_id, r.relation" + edge_meta + ","
                        " s.concept AS source_concept, t.concept AS target_concept"
                        " FROM knowledge_relations r"
                        " JOIN knowledge_items s ON s.id=r.source_id AND s.deleted_at IS NULL"
                        " JOIN knowledge_items t ON t.id=r.target_id AND t.deleted_at IS NULL"
                        " WHERE r.deleted_at IS NULL AND r.source_id IN (SELECT id FROM knowledge_items WHERE deleted_at IS NULL")
            edge_args = []
            if workspace_id:
                edge_sql += " AND workspace_id=?"
                edge_args.append(workspace_id)
            if library:
                edge_sql += " AND library=?"
                edge_args.append(library)
            edge_sql += ") AND r.target_id IN (SELECT id FROM knowledge_items WHERE deleted_at IS NULL"
            if workspace_id:
                edge_sql += " AND workspace_id=?"
                edge_args.append(workspace_id)
            if library:
                edge_sql += " AND library=?"
                edge_args.append(library)
            edge_sql += ") ORDER BY r.id"
            edges = conn.execute(edge_sql, edge_args).fetchall()
        return {
            "nodes": [
                # P13：在既有 3 键（id/concept/library）之上追加价值原料键，老键原样保留
                dict(n,
                     ev_support=int(ev_counts.get(n["id"], {}).get("supporting", 0)),
                     ev_context=int(ev_counts.get(n["id"], {}).get("contextual", 0)),
                     ev_contradict=int(ev_counts.get(n["id"], {}).get("contradicting", 0)))
                for n in nodes
            ],
            "edges": [
                dict(
                    {"source": e["source_id"], "target": e["target_id"],
                     "source_concept": e["source_concept"], "target_concept": e["target_concept"],
                     "relation": e["relation"]},
                    **{c: e[c] for c in e.keys() if c in ("provenance", "confidence", "directed")},
                )
                for e in edges
            ],
        }

    # ------------------------------------------------------------ dedupe / import / export

    def dedupe_check(self, candidates):
        """DOI/ISBN/标题归一化精确去重。candidates: [{title, doi, isbn}] → 命中列表。"""
        hits = []
        with self._connect() as conn:
            for c in candidates:
                doi = str(c.get("doi") or "").strip().lower()
                isbn = str(c.get("isbn") or "").strip().replace("-", "")
                title = self._normalize_title(str(c.get("title") or ""))
                row = None
                if doi:
                    row = conn.execute(
                        "SELECT id, title, doi FROM documents WHERE deleted_at IS NULL AND lower(doi)=?",
                        (doi,),
                    ).fetchone()
                if row is None and isbn:
                    row = conn.execute(
                        "SELECT id, title, isbn FROM documents WHERE deleted_at IS NULL AND"
                        " replace(isbn,'-','')=?", (isbn,),
                    ).fetchone()
                if row is None and title:
                    rows = conn.execute(
                        "SELECT id, title, doi FROM documents WHERE deleted_at IS NULL"
                    ).fetchall()
                    for r in rows:
                        if self._normalize_title(r["title"]) == title:
                            row = r
                            break
                if row is not None:
                    row_doi = str(row["doi"] or "")
                    hits.append({"candidate": c, "existing_id": row["id"],
                                 "existing_title": row["title"],
                                 "matched_by": "doi" if doi and row_doi.lower() == doi else ("isbn" if isbn else "title")})
        return {"hits": hits, "duplicate_count": len(hits)}

    def _normalize_title(self, title):
        return re.sub(r"\s+", "", title or "").lower()

    def import_bibtex(self, text, workspace_id="", skip_duplicates=True):
        """BibTeX 解析 + 批量导入（DOI/ISBN 命中默认跳过）。返回 imported/skipped。"""
        entries = self._parse_bibtex(text)
        imported, skipped = [], []
        for e in entries:
            check = self.dedupe_check([{"title": e.get("title"), "doi": e.get("doi"), "isbn": e.get("isbn")}])
            if skip_duplicates and check["duplicate_count"]:
                skipped.append({"title": e.get("title"), "reason": "duplicate",
                                "existing_id": check["hits"][0]["existing_id"]})
                continue
            doc = self.create_document({
                "title": e.get("title", ""), "type": "paper", "year": e.get("year"),
                "journal": e.get("journal", ""), "doi": e.get("doi", ""),
                "authors": e.get("authors", []), "tags": ["bibtex"],
                "workspace_id": workspace_id,
            })
            imported.append({"id": doc["id"], "title": doc["title"]})
        return {"imported": imported, "skipped": skipped,
                "imported_count": len(imported), "skipped_count": len(skipped)}

    def _parse_bibtex(self, text):
        entries = []
        # 先按顶层 @type{ 拆分条目，再在每条内解析字段
        starts = [m.start() for m in re.finditer(r"@\w+\s*\{", text)]
        for i, start in enumerate(starts):
            end = starts[i + 1] if i + 1 < len(starts) else len(text)
            chunk = text[start:end]
            hm = re.match(r"@(\w+)\s*\{\s*([^,\s]+)\s*,\s*", chunk)
            if not hm:
                continue
            kind, key = hm.group(1).lower(), hm.group(2).strip()
            body = chunk[hm.end():]
            # 去掉末尾可能残留的 "}"
            body = body.rstrip("}")
            fields = {}
            for fm in re.finditer(r"(\w+)\s*=\s*\{((?:[^{}]|\{[^{}]*\})*)\}", body, re.S):
                fields[fm.group(1).lower()] = fm.group(2).strip()
            authors = []
            if fields.get("author"):
                for a in re.split(r"\s+and\s+", fields["author"]):
                    a = a.strip().strip("{}").strip()
                    if a:
                        authors.append(a)
            try:
                year = int(fields.get("year", "").strip("{}"))
            except (ValueError, TypeError):
                year = None
            entries.append({
                "bibtex_key": key, "kind": kind,
                "title": fields.get("title", "").strip("{}"),
                "authors": authors, "year": year,
                "journal": fields.get("journal", fields.get("booktitle", "")).strip("{}"),
                "doi": fields.get("doi", "").strip("{}"),
                "isbn": fields.get("isbn", "").strip("{}"),
            })
        return entries

    def import_doi(self, doi, workspace_id=""):
        """DOI 元数据导入（Crossref API）。"""
        doi = str(doi or "").strip()
        if not doi:
            raise DomainError("doi is required")
        url = "https://api.crossref.org/works/" + urllib.parse.quote(doi)
        req = urllib.request.Request(url, headers={"User-Agent": "dsh-literature/0.2 (mailto:dev@localhost)"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise DomainError(f"crossref fetch failed: {exc}")
        msg = data.get("message", {})
        authors = [
            (a.get("given", "") + " " + a.get("family", "")).strip()
            for a in msg.get("author", [])
        ]
        year = None
        for k in ("published-print", "published-online", "issued"):
            dp = msg.get(k, {}).get("date-parts", [[None]])[0][0]
            if dp:
                year = int(dp)
                break
        doc = self.create_document({
            "title": (msg.get("title") or [""])[0], "type": "paper",
            "authors": authors, "year": year,
            "journal": (msg.get("container-title") or [""])[0],
            "doi": doi, "url": msg.get("URL", ""),
            "tags": ["doi-import"], "workspace_id": workspace_id,
        })
        return doc

    def export_bibtex(self, ids, workspace_id=""):
        entries = []
        with self._connect() as conn:
            for did in ids:
                row = conn.execute(
                    "SELECT * FROM documents WHERE id=? AND workspace_id=? AND deleted_at IS NULL",
                    (int(did), workspace_id),
                ).fetchone()
                if row is None:
                    continue
                d = dict(row)
                authors = _json_loads(d.get("authors_json"))
                entries.append(
                    "@article{" + str(d["id"]) + ",\n"
                    "  title = {" + d["title"] + "},\n"
                    "  author = {" + " and ".join(authors) + "},\n"
                    + (f"  journal = {{{d['journal']}}},\n" if d.get("journal") else "")
                    + (f"  year = {{{d['year']}}},\n" if d.get("year") else "")
                    + (f"  doi = {{{d['doi']}}},\n" if d.get("doi") else "")
                    + "}"
                )
        return "\n\n".join(entries)
