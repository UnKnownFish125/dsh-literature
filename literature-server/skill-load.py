#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""skill-load — 主动取一个 literature 技能的内容（零自动注入）。

用法:
  skill-load.py --list                    列出技能（slug + L0 摘要）
  skill-load.py --slug lieflat-charts     打印该技能最新版本的 SKILL.md 正文
  skill-load.py --slug X --with-files     额外列出附件清单（不含内容）

设计：技能只存在 literature 库里，**不部署到 DSH 发现目录**，
因此不会出现在任何会话的 skill catalog 中；由用户主动发起后才取用内容。
"""
import argparse, json, os, sqlite3, sys

DB = os.environ.get("LITERATURE_DB", "/www/dsh-literature-deploy/literature-server/data/literature.db")


def _conn():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def cmd_list(workspace_id=""):
    with _conn() as c:
        sql = ("SELECT s.slug, s.title, s.scope, s.lifecycle, s.visibility, "
               "(SELECT summary_l0 FROM skill_versions v WHERE v.skill_id=s.id "
               " AND summary_l0!='' ORDER BY version DESC LIMIT 1) l0 "
               "FROM skills s WHERE s.deleted_at IS NULL ")
        args = []
        if workspace_id:
            sql += "AND ((s.scope='global' AND s.workspace_id IS NULL) OR (s.scope='workspace' AND s.workspace_id=?)) "
            args.append(workspace_id)
        sql += "ORDER BY s.updated_at DESC"
        rows = c.execute(sql, args).fetchall()
    if not rows:
        print("（无技能）")
        return
    print(f"共 {len(rows)} 个技能：")
    for r in rows:
        print(f"  {r['slug']:32s} [{r['scope']}/{r['lifecycle']}/{r['visibility']}] {(r['l0'] or r['title'] or '')[:60]}")


def cmd_show(slug, workspace_id="", with_files=False):
    with _conn() as c:
        sql = "SELECT * FROM skills WHERE slug=? AND deleted_at IS NULL"
        args = [slug]
        if workspace_id:
            sql += " AND ((scope='global' AND workspace_id IS NULL) OR (scope='workspace' AND workspace_id=?))"
            args.append(workspace_id)
        s = c.execute(sql + " ORDER BY updated_at DESC LIMIT 1", args).fetchone()
        if s is None:
            print(f"技能不存在或无权访问: {slug}", file=sys.stderr)
            return 1
        v = c.execute("SELECT * FROM skill_versions WHERE skill_id=? ORDER BY version DESC LIMIT 1",
                      (s["id"],)).fetchone()
        if v is None:
            print(f"技能 {slug} 没有版本", file=sys.stderr)
            return 1
        print(f"<!-- skill: {slug} v{v['version']} review={v['review_status']} "
              f"sha256={v['content_sha256'][:12]} -->")
        print(v["skill_md"], end="" if v["skill_md"].endswith("\n") else "\n")
        if with_files:
            fs = c.execute("SELECT rel_path, size_bytes FROM skill_files WHERE skill_version_id=? ORDER BY rel_path",
                           (v["id"],)).fetchall()
            print(f"\n<!-- 附件 {len(fs)} 个 -->")
            for f in fs:
                print(f"<!--   {f['rel_path']} ({f['size_bytes']}B) -->")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--slug")
    ap.add_argument("--workspace-id", default="")
    ap.add_argument("--with-files", action="store_true")
    a = ap.parse_args()
    if a.list:
        cmd_list(a.workspace_id)
    elif a.slug:
        sys.exit(cmd_show(a.slug, a.workspace_id, a.with_files))
    else:
        ap.print_help()
