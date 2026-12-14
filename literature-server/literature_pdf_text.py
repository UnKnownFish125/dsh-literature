#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_pdf_text.py — PDF 附件 → `documents.full_text` 抽取（P17 / task-24）

背景
----
`documents` 里 12 份文献的 PDF 都挂在 `data/attachments/`，但 `full_text` 是空的
（只有 doc#3 有 1876 字符）。夜间 job `literature_nightly.py::run_once` 的入口条件是
`lifecycle_status='active' AND full_text != ''` ⇒ 这 12 份**按设计被跳过**，永远不产证据。
根因是**整条链路里没有 PDF 解析**：本脚本补上这一段。

做法
----
* 用 **`pdftotext`（poppler，/usr/bin/pdftotext）** 抽取；`-layout` 保留版面（默认开）。
* `attachment_path` 存的是**文件名**，真实路径 = `<db 同级的 attachments 目录>/<文件名>`
  （默认 `data/attachments/`）。解析时做 basename + realpath 包含性校验，防路径逃逸。
* 抽取前用 `attachment_sha256` 与文件字节比对（不一致只报告、默认跳过：文件可能被换过）。
* **默认 dry-run 只统计不写**；`--write` 才写库，且**先自动备份**（sqlite backup API）。
* **幂等**：只处理 `full_text` 为空的行，UPDATE 带 `AND (full_text IS NULL OR full_text='')`
  守卫 ⇒ 重复跑第 2 次新增 0。要重抽用 `--force`。
* 只写 `documents.full_text`（+ `updated_at`），**不碰任何其它字段/表**。
* 扫描版 PDF（无文字层）抽出来会远低于 `--min-chars`（默认 200）⇒ 记为 `no_text_layer`，
  **不写库**（如实报告，不硬凑）。

也给服务端复用
--------------
`literature_domain.update_document()` 在**附件变更时**调用本模块的
`extract_attachment_text()` 自动补 `full_text`（只加不改语义、失败只写日志）。
hook 侧用有界参数 `ATTACH_HOOK_MAX_PAGES/CHARS/TIMEOUT`，避免 PATCH 请求长时间阻塞。

用法
----
  P=/opt/AstrBot/venv/bin/python3
  $P literature_pdf_text.py                        # dry-run（默认，只统计）
  $P literature_pdf_text.py --self-test            # 自检：合成一份最小 PDF 走通全链路
  $P literature_pdf_text.py --doc-id 6 --doc-id 7  # 只看指定文档
  $P literature_pdf_text.py --write                # 真写（自动备份）
  $P literature_pdf_text.py --write --report-json /tmp/p17.json

红线
----
* 不起/不重启任何服务；不调用任何网络接口。
* 默认只读；`--write` 前自动备份，且只 UPDATE `full_text`。
"""

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

DB_PATH = "/www/dsh-literature-deploy/literature-server/data/literature.db"
PDFTOTEXT_CANDIDATES = ("/usr/bin/pdftotext", "/usr/local/bin/pdftotext", "pdftotext")

MIN_USEFUL_CHARS = 200          # 低于此值视为「文字层缺失/扫描版」，不写库
ATTACH_HOOK_MAX_PAGES = 40      # 服务端 hook 的页数上限（防 PATCH 阻塞）
ATTACH_HOOK_MAX_CHARS = 200000  # 服务端 hook 的字符上限
ATTACH_HOOK_TIMEOUT = 60        # 服务端 hook 的单次超时（秒）
DEFAULT_TIMEOUT = 300           # CLI 批量抽取的单次超时（秒）
SAMPLE_CHARS = 160


# ────────────────────────────────────────────────────────────── 基础工具

def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def connect_ro(db_path):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def connect_rw(db_path):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def find_pdftotext():
    for cand in PDFTOTEXT_CANDIDATES:
        if os.path.sep in cand:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return ""


def attachments_dir(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "attachments")


def resolve_attachment(attachment_path, attach_dir):
    """`attachment_path`（存的是文件名）→ 真实路径。返回 (path, error)。"""
    name = os.path.basename(str(attachment_path or "").strip())
    if not name:
        return None, "attachment_path 为空"
    path = os.path.join(attach_dir, name)
    real = os.path.realpath(path)
    if not real.startswith(os.path.realpath(attach_dir) + os.sep):
        return None, "路径逃逸（拒绝）"
    if not os.path.isfile(real):
        return None, "文件不存在: %s" % real
    return real, ""


# ────────────────────────────────────────────────────────────── 抽取

def extract_pdf_text(pdf_path, layout=True, max_pages=0, max_chars=0,
                     timeout=DEFAULT_TIMEOUT, pdftotext=""):
    """pdftotext 抽文本。返回 {ok, text, chars, pages, error}。**不抛异常。**"""
    exe = pdftotext or find_pdftotext()
    if not exe:
        return {"ok": False, "text": "", "chars": 0, "pages": 0,
                "error": "找不到 pdftotext（poppler 未安装？）"}
    cmd = [exe, "-enc", "UTF-8"]
    if layout:
        cmd.append("-layout")
    if max_pages and max_pages > 0:
        cmd += ["-l", str(int(max_pages))]
    cmd += [pdf_path, "-"]          # 输出到 stdout
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "chars": 0, "pages": 0,
                "error": "pdftotext 超时（>%ss）" % timeout}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "text": "", "chars": 0, "pages": 0, "error": "pdftotext 调用失败: %r" % (exc,)}
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "text": "", "chars": 0, "pages": 0,
                "error": "pdftotext 退出码 %d: %s" % (proc.returncode, err[:200])}
    text = (proc.stdout or b"").decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    pages = text.count("\f") + 1 if text else 0
    if max_chars and max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars]
    return {"ok": True, "text": text, "chars": len(text), "pages": pages, "error": ""}


def extract_attachment_text(attachment_name, attach_dir="", max_pages=0, max_chars=0,
                            timeout=DEFAULT_TIMEOUT, layout=True):
    """给服务端 hook 复用：文件名 → 文本。返回 {ok, text, chars, pages, path, error}。"""
    attach_dir = attach_dir or attachments_dir(DB_PATH)
    path, err = resolve_attachment(attachment_name, attach_dir)
    if err:
        return {"ok": False, "text": "", "chars": 0, "pages": 0, "path": "", "error": err}
    out = extract_pdf_text(path, layout=layout, max_pages=max_pages,
                           max_chars=max_chars, timeout=timeout)
    out["path"] = path
    return out


# ────────────────────────────────────────────────────────────── 计划

def build_plan(conn, attach_dir, doc_ids=None, force=False, layout=True,
               max_pages=0, max_chars=0, min_chars=MIN_USEFUL_CHARS,
               timeout=DEFAULT_TIMEOUT, verify_sha=True):
    """逐文档给出「要不要抽、能不能抽、抽到多少」。只读。"""
    sql = ("SELECT id, title, full_text, attachment_path, attachment_sha256,"
           " lifecycle_status, workspace_id FROM documents WHERE deleted_at IS NULL")
    args = []
    if doc_ids:
        sql += " AND id IN (%s)" % ",".join("?" * len(doc_ids))
        args += [int(i) for i in doc_ids]
    sql += " ORDER BY id"
    rows = conn.execute(sql, args).fetchall()
    plan = []
    for row in rows:
        item = {"id": row["id"], "title": (row["title"] or "")[:70],
                "attachment": os.path.basename(row["attachment_path"] or ""),
                "full_text_len": len(row["full_text"] or ""),
                "lifecycle_status": row["lifecycle_status"], "status": "", "chars": 0,
                "pages": 0, "sha_match": None, "sample": "", "text_sha256": "", "error": ""}
        if item["full_text_len"] > 0 and not force:
            item["status"] = "skipped_has_text"
            plan.append(item)
            continue
        if not item["attachment"]:
            item["status"] = "no_attachment"
            plan.append(item)
            continue
        path, err = resolve_attachment(item["attachment"], attach_dir)
        if err:
            item["status"] = "missing_file"
            item["error"] = err
            plan.append(item)
            continue
        if verify_sha and row["attachment_sha256"]:
            got = sha256_file(path)
            item["sha_match"] = (got == row["attachment_sha256"])
            if not item["sha_match"]:
                item["status"] = "sha_mismatch"
                item["error"] = "attachment_sha256 不符（文件可能被换过）：db=%s file=%s" % (
                    row["attachment_sha256"][:12], got[:12])
                plan.append(item)
                continue
        out = extract_pdf_text(path, layout=layout, max_pages=max_pages,
                               max_chars=max_chars, timeout=timeout)
        item["chars"], item["pages"] = out["chars"], out["pages"]
        item["error"] = out["error"]
        if not out["ok"]:
            item["status"] = "pdftotext_error"
        elif out["chars"] < min_chars:
            item["status"] = "no_text_layer"
            item["sample"] = out["text"][:SAMPLE_CHARS].replace("\n", "⏎")
        else:
            item["status"] = "ok"
            item["text_sha256"] = hashlib.sha256(out["text"].encode("utf-8")).hexdigest()[:16]
            item["sample"] = out["text"][:SAMPLE_CHARS].replace("\n", "⏎")
        item["_text"] = out["text"] if item["status"] == "ok" else ""
        plan.append(item)
    return plan


def do_backup(db_path, backup_dir, tag=""):
    os.makedirs(backup_dir, exist_ok=True)
    dst = os.path.join(backup_dir, "%s.bak-p17pdf-%s%s"
                       % (os.path.basename(db_path), time.strftime("%Y%m%d-%H%M%S"), tag))
    src = sqlite3.connect(db_path, timeout=30)
    try:
        out = sqlite3.connect(dst)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    return dst


def fingerprint(conn):
    return {"documents": conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
            "full_text_chars": conn.execute(
                "SELECT COALESCE(SUM(LENGTH(full_text)),0) FROM documents").fetchone()[0],
            "evidence": conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]}


# ────────────────────────────────────────────────────────────── 自检

def _write_minimal_pdf(path, text="Hello P17 pdf selftest"):
    """手搓一份最小合法 PDF（自带正确 xref 偏移），用于自检——不依赖任何第三方库。"""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    stream = ("BT /F1 16 Tf 20 120 Td (%s) Tj ET" % text).encode("utf-8")
    objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_at = len(out)
    out += b"xref\n0 %d\n" % (len(objs) + 1)
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += (b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
            % (len(objs) + 1, xref_at))
    with open(path, "wb") as fh:
        fh.write(bytes(out))
    return path


def self_test():
    exe = find_pdftotext()
    print("pdftotext: %s" % (exe or "（未找到！）"))
    if not exe:
        return 1
    ver = subprocess.run([exe, "-v"], capture_output=True)
    print("  %s" % (ver.stderr or ver.stdout).decode("utf-8", "replace").splitlines()[0])
    tmp = tempfile.mkdtemp(prefix="p17-selftest-")
    try:
        pdf = _write_minimal_pdf(os.path.join(tmp, "hello.pdf"))
        res = extract_pdf_text(pdf, layout=True)
        print("  自造 PDF: %s (%d 字节)" % (pdf, os.path.getsize(pdf)))
        print("  抽取: ok=%s chars=%d pages=%d err=%s" % (res["ok"], res["chars"], res["pages"], res["error"]))
        print("  文本: %r" % res["text"].strip()[:80])
        ok = res["ok"] and "Hello P17" in res["text"]
        print("  自检: %s" % ("PASS" if ok else "FAIL"))
        # 路径逃逸防护自检
        bad, err = resolve_attachment("../../etc/passwd", tmp)
        print("  逃逸防护: %s (%s)" % ("PASS" if bad is None else "FAIL", err))
        return 0 if (ok and bad is None) else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ────────────────────────────────────────────────────────────── CLI

def main(argv=None):
    ap = argparse.ArgumentParser(description="PDF 附件 → documents.full_text（默认 dry-run）")
    ap.add_argument("--db", default=DB_PATH, help="SQLite 库绝对路径")
    ap.add_argument("--attachments-dir", default="", help="附件目录（默认取库同级 attachments/）")
    ap.add_argument("--doc-id", action="append", type=int, default=[], help="只处理指定文档（可重复）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 份（0=不限）")
    ap.add_argument("--write", action="store_true", help="真正写库（缺省只统计）")
    ap.add_argument("--dry-run", action="store_true", help="显式只统计（默认行为）")
    ap.add_argument("--force", action="store_true", help="已有 full_text 的也重抽")
    ap.add_argument("--min-chars", type=int, default=MIN_USEFUL_CHARS,
                    help="低于该字符数视为无文字层，不写库（默认 %d）" % MIN_USEFUL_CHARS)
    ap.add_argument("--max-pages", type=int, default=0, help="只抽前 N 页（0=全部）")
    ap.add_argument("--max-chars", type=int, default=0, help="最多存 N 字符（0=不限）")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="单份 PDF 抽取超时（秒）")
    ap.add_argument("--no-layout", action="store_true", help="不加 -layout（默认加）")
    ap.add_argument("--no-verify-sha", action="store_true", help="跳过 attachment_sha256 校验")
    ap.add_argument("--backup-dir", default="", help="备份目录（默认 <库同级>/backups）")
    ap.add_argument("--no-auto-backup", action="store_true", help="--write 时不自动备份（不建议）")
    ap.add_argument("--report-json", default="", help="把结果写到该 JSON 路径")
    ap.add_argument("--self-test", action="store_true", help="自检：合成最小 PDF 走通抽取链路")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    db_path = os.path.abspath(args.db)
    if not os.path.isfile(db_path):
        print("库不存在: %s" % db_path)
        return 2
    attach_dir = args.attachments_dir or attachments_dir(db_path)
    backup_dir = args.backup_dir or os.path.join(os.path.dirname(db_path), "backups")
    write = bool(args.write) and not args.dry_run

    print("=" * 78)
    print("literature_pdf_text.py  mode=%s  db=%s" % ("WRITE" if write else "dry-run", db_path))
    print("attachments = %s（%d 个文件）" % (attach_dir, len(os.listdir(attach_dir)) if os.path.isdir(attach_dir) else 0))
    print("pdftotext   = %s | min_chars=%d layout=%s max_pages=%s max_chars=%s"
          % (find_pdftotext() or "（未找到）", args.min_chars, not args.no_layout,
             args.max_pages or "全部", args.max_chars or "不限"))
    print("=" * 78)

    conn = connect_ro(db_path)
    try:
        plan = build_plan(conn, attach_dir, doc_ids=args.doc_id, force=args.force,
                          layout=not args.no_layout, max_pages=args.max_pages,
                          max_chars=args.max_chars, min_chars=args.min_chars,
                          timeout=args.timeout, verify_sha=not args.no_verify_sha)
        before = fingerprint(conn)
    finally:
        conn.close()

    todo = [p for p in plan if p["status"] == "ok"]
    if args.limit and args.limit > 0:
        todo = todo[:args.limit]
        keep = {p["id"] for p in todo}
        plan = [p for p in plan if p["id"] in keep or p["status"] != "ok"]
    by_status = {}
    for p in plan:
        by_status[p["status"]] = by_status.get(p["status"], 0) + 1

    print("\n---- 逐份结果 ----")
    for p in plan:
        print("  doc#%-3d %-22s %-14s chars=%-7d pages=%-4d %s"
              % (p["id"], p["attachment"][:22] or "(无附件)", p["status"], p["chars"], p["pages"],
                 ("sha=%s" % ("ok" if p["sha_match"] else "MISMATCH")) if p["sha_match"] is not None else ""))
        if p["error"]:
            print("        err: %s" % p["error"])
        if p["sample"]:
            print("        sample: %s" % p["sample"][:110])
    print("\n---- 汇总 ----")
    print("  待抽取(ok) %d ｜ %s" % (len(todo), " ".join("%s=%d" % kv for kv in sorted(by_status.items()))))
    print("  可写字符数合计: %d" % sum(p["chars"] for p in todo))

    report = {"mode": "write" if write else "dry-run", "db": db_path,
              "attachments_dir": attach_dir, "pdftotext": find_pdftotext(),
              "plan": [{k: v for k, v in p.items() if not k.startswith("_")} for p in plan],
              "by_status": by_status, "todo": len(todo), "before": before}

    if not write:
        print("\n[dry-run] 未写库。真写请加 --write（会先自动备份）。")
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
            print("报告: %s" % args.report_json)
        return 0

    if not todo:
        print("\n[write] 没有需要写的文档（幂等：未发起任何事务）")
        return 0

    md5_before = md5_file(db_path)
    if not args.no_auto_backup:
        dst = do_backup(db_path, backup_dir, "-pdftext")
        print("\n[write] 自动备份: %s" % dst)
    conn = connect_rw(db_path)
    written = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        for p in todo:
            text = p["_text"]
            cur = conn.execute(
                "UPDATE documents SET full_text=?, updated_at=?"
                " WHERE id=? AND deleted_at IS NULL AND (full_text IS NULL OR full_text='')",
                (text, time.time(), p["id"]))
            p["written"] = bool(cur.rowcount)
            written += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    conn = connect_ro(db_path)
    try:
        after = fingerprint(conn)
    finally:
        conn.close()
    md5_after = md5_file(db_path)
    report["written"] = written
    report["after"] = after
    report["md5_before"], report["md5_after"] = md5_before, md5_after

    print("\n[write] 写入 %d 份文档的 full_text" % written)
    print("  库 md5: 前 %s\n          后 %s" % (md5_before, md5_after))
    print("  自检 documents=%d（应不变）full_text 字符 %d → %d（应 +%d）"
          % (after["documents"], before["full_text_chars"], after["full_text_chars"],
             sum(len(p["_text"]) for p in todo)))
    if args.report_json:
        with open(args.report_json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print("报告: %s" % args.report_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
