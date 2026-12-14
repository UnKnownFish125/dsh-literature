#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_evidence_edges.py — 从 evidence 推导「带立场」的知识↔知识边

背景
----
现有 knowledge_relations 里的边全部来自向量 kNN（relation='相关'，无立场、无来源）。
本 job 改为从 evidence(claim/stance/confidence) + evidence_source 推导带立场的边：

    stance=supporting    → relation='支持'   directed=1
    stance=contradicting → relation='反驳'   directed=1
    stance=contextual    → relation='同源'   directed=0

一律 provenance='evidence'、confidence=evidence.confidence、origin_id=evidence.id，
每条边都能用 origin_id join 回 evidence 表。

两种推导规则（本库真实现状决定了必须都支持）
------------------------------------------
shared（任务书原文规则）：同一条 evidence 行同时挂在 A、B 两个知识点上。
    ⚠ 实测：本库 53 条 evidence 各只挂 1 个知识点（evidence_source 53 行 ↔ 53 个 evidence），
      该规则当前候选 = 0。
claim（claim 等价类）：同一句 claim 被重复建成了多条 evidence 行，各自挂在不同知识点上
      （literature_link_evidence 每次调用都新建 evidence 行，见 evidence 表里
       "Prompt caching reduces API costs..." 有 id 5/11/18/33/54 五条）
      ⇒ 归一化（strip + 小写 + 折叠空白）后 claim 相同的知识点两两建边。
      origin_id 取「挂在 source 端点上、id 最小的那条 evidence」，仍可 100% 溯源。

stance 解析策略（--stance-policy）
--------------------------------
strict（默认）：两端 stance 一致才取该立场（都 supporting→支持，都 contradicting→反驳），
                其余一律降级为 '同源'（directed=0）——不制造夸大断言。
origin       ：以 source 端点那条 evidence 的 stance 为准（方向确定、可溯源）。

同名重复知识点（lead 裁决 2026-10-02）
------------------------------------
两端 concept 归一化后**完全相同**的对 → relation='同义'、directed=0（其余字段不变）。
本库存在大量同名重复条目（5×'prompt caching'、4×'提示缓存'、3×'朴素全上下文缓存'…），
这类对不是新知关联，但它们是**带证据背书的去重信号**，因此建 '同义' 边而不是丢弃或
误标成 '支持'。想完全跳过它们用 --exclude-same-concept。

claim 归一化规则（写进验收）
--------------------------
norm_claim() = 去掉首尾空白 → 把所有连续空白（含换行/制表）折叠成单个空格 → 整体转小写。
**标点不处理**（句末句号/逗号保留），**不做模糊/相似度匹配**（避免假边）。
即："Prompt caching  reduces\nAPI costs." 与 "prompt caching reduces api costs." 视为同一 claim；
而 "...costs." 与 "...costs" 目前算两个不同 claim（保守）。

安全约束
--------
* 默认 **只统计不写**；必须显式 --write 才插入（任务书要求「默认只统计不写」）。
* 只 INSERT knowledge_relations；绝不 UPDATE/DELETE evidence / evidence_source /
  既有 knowledge_relations 行。写前写后打印这三张表的校验和以自证未被动过。
* 幂等：同一 (source_id,target_id,relation,provenance,origin_id) 不重复插入。
* 需要 knowledge_relations 已有 provenance/confidence/directed/origin_id 四列
  （P0 迁移 task-4）；缺列时 --write 直接拒绝并给出提示，dry-run 仍可统计。
* 不重启任何服务。

用法
----
  python3 literature_evidence_edges.py                      # dry-run（默认）
  python3 literature_evidence_edges.py --dry-run            # 同上
  python3 literature_evidence_edges.py --write              # 真写（需 P0 迁移完成）
  python3 literature_evidence_edges.py --rule shared        # 只用任务书原文规则
  python3 literature_evidence_edges.py --report-json /tmp/p1.json
"""

import argparse
import collections
import hashlib
import itertools
import json
import os
import re
import sqlite3
import sys
import time

DB_PATH = "/www/dsh-literature-deploy/literature-server/data/literature.db"

RELATION_BY_STANCE = {
    "supporting": "支持",
    "contradicting": "反驳",
    "contextual": "同源",
}
SAME_CONCEPT_RELATION = "同义"          # 两端概念名（归一化后）相同的对 → 带证据的去重信号
DIRECTED_BY_RELATION = {"支持": 1, "反驳": 1, "同源": 0, "同义": 0}
PROVENANCE = "evidence"
NEEDED_COLUMNS = ("provenance", "confidence", "directed", "origin_id")

_WS_RE = re.compile(r"\s+")


def norm_claim(text):
    """claim 归一化：去首尾、折叠空白、统一小写（不做模糊匹配，避免假边）。"""
    return _WS_RE.sub(" ", (text or "").strip()).lower()


def connect_ro(db_path):
    """只读连接：dry-run 用它，物理上不可能写库。"""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def connect_rw(db_path):
    """写连接：与 literature_domain.LiteratumStore._connect 同样的 pragma。"""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def db_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def relations_columns(conn):
    return {r["name"] for r in conn.execute("PRAGMA table_info(knowledge_relations)")}


def table_checksum(conn, table, cols):
    """轻量校验和：用于自证 evidence / evidence_source / 既有边未被改动。"""
    expr = ", ".join("COALESCE(SUM(LENGTH(CAST(%s AS TEXT))),0)" % c for c in cols)
    row = conn.execute("SELECT COUNT(*), %s FROM %s" % (expr, table)).fetchone()
    return {"rows": row[0], "len_sum": row[1]}


def snapshot_fingerprints(conn):
    return {
        "evidence": table_checksum(conn, "evidence", ["claim", "stance", "evidence_text", "confidence"]),
        "evidence_source": table_checksum(conn, "evidence_source", ["evidence_id", "knowledge_item_id"]),
        "knowledge_relations": table_checksum(conn, "knowledge_relations", ["source_id", "target_id", "relation"]),
    }


def load_links(conn):
    """活跃的 evidence↔knowledge_item 挂载（已删 evidence / 挂载 / 知识点都剔除；
    已归档知识点与图谱构建器 build3.py 的过滤保持一致：archived=0）。"""
    rows = conn.execute(
        """
        SELECT e.id AS eid, e.claim AS claim, e.stance AS stance, e.confidence AS confidence,
               es.knowledge_item_id AS kid, k.concept AS concept,
               k.workspace_id AS kws, k.library AS library
        FROM evidence e
        JOIN evidence_source es ON es.evidence_id = e.id AND es.deleted_at IS NULL
        JOIN knowledge_items k ON k.id = es.knowledge_item_id
        WHERE e.deleted_at IS NULL AND k.deleted_at IS NULL AND k.archived = 0
        ORDER BY e.id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def _pick_sides(side_a, side_b, stance_policy):
    """两端各取 id 最小的 evidence 行，按策略解析该对的 stance 与 origin_id。"""
    ea = min(side_a, key=lambda x: x["eid"])
    eb = min(side_b, key=lambda x: x["eid"])
    if stance_policy == "origin":
        stance = ea["stance"]
    else:  # strict
        stance = ea["stance"] if ea["stance"] == eb["stance"] else "contextual"
    return ea, eb, stance


def _emit(source, target, ea, eb, stance, rule, out, seen, same_concept=False):
    """写出一条候选边（按幂等键去重）。同源/同义为无向边，统一 (min_id → max_id) 规范化。

    同名重复知识点（概念名归一化后相同）→ relation='同义'（directed=0），stance 不影响它；
    其余按 stance 取 支持/反驳/同源。
    """
    relation = SAME_CONCEPT_RELATION if same_concept else RELATION_BY_STANCE[stance]
    directed = DIRECTED_BY_RELATION[relation]
    s, t, o = source, target, ea["eid"]
    if not directed and s > t:
        s, t, o = t, s, eb["eid"]
    key = (s, t, relation, PROVENANCE, o)
    pair = {
        "source_id": s, "target_id": t, "relation": relation, "provenance": PROVENANCE,
        "confidence": ea["confidence"], "directed": directed, "origin_id": o,
        "source_concept": ea["concept"] if s == source else eb["concept"],
        "target_concept": eb["concept"] if s == source else ea["concept"],
        "workspace_id": ea["kws"] if s == source else eb["kws"],
        "rule": rule, "same_concept": bool(same_concept),
        "peer_eid": eb["eid"] if s == source else ea["eid"],
        "origin_eid": ea["eid"],
    }
    if key in seen:
        seen[key]["dup_rules"].add(rule)
        return False
    pair["dup_rules"] = {rule}
    seen[key] = pair
    out.append(pair)
    return True


def _same_concept(ea, eb):
    return norm_claim(ea["concept"]) == norm_claim(eb["concept"])


def collect_candidates(links, rule, stance_policy, exclude_same_concept=False):
    """返回 (edges, stats)。edges 已按幂等键去重。

    exclude_same_concept=True 时，两端 concept 归一化后相同的对（同名重复知识点）不建边，
    只统计到 stats['skipped_same_concept']（默认 False，即照建）。
    """
    out = []
    seen = {}
    stats = {"shared_pairs": 0, "claim_classes": 0, "claim_pairs": 0, "skipped_single": 0,
             "skipped_same_concept": 0}

    if rule in ("shared", "both"):
        # 规则 A：同一条 evidence 行挂在 >=2 个知识点上
        by_eid = collections.defaultdict(lambda: collections.defaultdict(list))
        for r in links:
            by_eid[r["eid"]][r["kid"]].append(r)
        multi = 0
        for eid, by_kid in by_eid.items():
            if len(by_kid) < 2:
                stats["skipped_single"] += 1
                continue
            multi += 1
            for a, b in itertools.combinations(sorted(by_kid), 2):
                ea = min(by_kid[a], key=lambda x: x["eid"])
                eb = min(by_kid[b], key=lambda x: x["eid"])
                same = _same_concept(ea, eb)
                if exclude_same_concept and same:
                    stats["skipped_same_concept"] += 1
                    continue
                # 同一条 evidence ⇒ 两端 stance 必然一致，policy 不影响结果
                _emit(a, b, ea, eb, ea["stance"], "shared", out, seen, same_concept=same)
                stats["shared_pairs"] += 1
        stats["shared_multi_evidence"] = multi

    if rule in ("claim", "both"):
        # 规则 B：归一化 claim 相同的（多条）evidence 行 → 端点两两建边
        by_claim = collections.defaultdict(lambda: collections.defaultdict(list))
        for r in links:
            by_claim[norm_claim(r["claim"])][r["kid"]].append(r)
        for _claim, by_kid in by_claim.items():
            if len(by_kid) < 2:
                continue
            stats["claim_classes"] += 1
            for a, b in itertools.combinations(sorted(by_kid), 2):
                ea, eb, stance = _pick_sides(by_kid[a], by_kid[b], stance_policy)
                same = _same_concept(ea, eb)
                if exclude_same_concept and same:
                    stats["skipped_same_concept"] += 1
                    continue
                _emit(a, b, ea, eb, stance, "claim", out, seen, same_concept=same)
                stats["claim_pairs"] += 1

    for p in out:
        p["dup_rules"] = sorted(p["dup_rules"])
    out.sort(key=lambda p: (p["source_id"], p["target_id"], p["origin_id"]))
    return out, stats


def existing_edge_ids(conn, has_cols):
    """返回已存在的幂等键集合（仅活跃行）。缺列时退化为 (s,t,relation,None,None)。"""
    if has_cols:
        rows = conn.execute(
            "SELECT source_id, target_id, relation, provenance, origin_id"
            " FROM knowledge_relations WHERE deleted_at IS NULL"
        ).fetchall()
        return {(r["source_id"], r["target_id"], r["relation"], r["provenance"], r["origin_id"]) for r in rows}
    rows = conn.execute(
        "SELECT source_id, target_id, relation FROM knowledge_relations WHERE deleted_at IS NULL"
    ).fetchall()
    return {(r["source_id"], r["target_id"], r["relation"], None, None) for r in rows}


def edge_key(e):
    return (e["source_id"], e["target_id"], e["relation"], e["provenance"], e["origin_id"])


def print_counts(title, edges):
    """按最终 relation 分类计数（支持/反驳/同源/同义）。"""
    by_rel = collections.Counter(e["relation"] for e in edges)
    print("%s：合计 %d 条  | 支持=%d  反驳=%d  同源=%d  同义=%d"
          % (title, len(edges), by_rel["支持"], by_rel["反驳"], by_rel["同源"], by_rel["同义"]))
    return by_rel


def main(argv=None):
    ap = argparse.ArgumentParser(description="从 evidence 推导带立场的 knowledge_relations 边")
    ap.add_argument("--db", default=DB_PATH, help="SQLite 库绝对路径")
    ap.add_argument("--rule", choices=["shared", "claim", "both"], default="both")
    ap.add_argument("--stance-policy", choices=["strict", "origin"], default="strict")
    ap.add_argument("--write", action="store_true", help="真正插入（缺省只统计不写）")
    ap.add_argument("--dry-run", action="store_true", help="显式只统计（默认行为，兼容写法）")
    ap.add_argument("--exclude-same-concept", action="store_true",
                    help="不建「两端概念名相同」的边（同名重复知识点互连，默认照建）")
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--report-json", default="", help="把统计结果写到该路径（JSON）")
    args = ap.parse_args(argv)

    db_path = os.path.abspath(args.db)
    write = args.write and not args.dry_run
    report = {"db": db_path, "rule": args.rule, "stance_policy": args.stance_policy,
              "mode": "write" if write else "dry-run", "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    print("=" * 78)
    print("literature_evidence_edges.py  mode=%s  rule=%s  stance_policy=%s"
          % (report["mode"], args.rule, args.stance_policy))
    print("db = %s" % db_path)
    print("=" * 78)

    if not os.path.exists(db_path):
        print("FATAL: 库不存在 %s" % db_path)
        return 1

    conn = connect_rw(db_path) if write else connect_ro(db_path)
    try:
        cols = relations_columns(conn)
        has_cols = set(NEEDED_COLUMNS).issubset(cols)
        report["has_metadata_columns"] = has_cols
        print("knowledge_relations 列: %s" % sorted(cols))
        print("元数据四列(provenance/confidence/directed/origin_id) 是否齐备: %s" % ("是" if has_cols else "否 — P0 迁移未落"))
        if write and not has_cols:
            print("\nREFUSED: 缺 %s 列，拒绝写入。请先完成 P0 迁移（task-4）后重试。"
                  % sorted(set(NEEDED_COLUMNS) - cols))
            return 2

        links = load_links(conn)
        n_eid = len({r["eid"] for r in links})
        n_kid = len({r["kid"] for r in links})
        print("\n活跃 evidence↔知识点 挂载: %d 行（evidence %d 条 / 知识点 %d 个）" % (len(links), n_eid, n_kid))
        report["links"] = len(links)
        report["linked_evidence"] = n_eid
        report["linked_items"] = n_kid

        # 现状说明：所有 evidence 各挂几个知识点
        per_e = collections.Counter()
        for r in links:
            per_e[r["eid"]] += 1
        print("每条 evidence 挂载的知识点数分布: %s"
              % dict(sorted(collections.Counter(per_e.values()).items())))
        print("  ⇒ 规则 shared（同一条 evidence 挂 >=2 知识点）候选 = %d 对"
              % sum(1 for v in per_e.values() if v >= 2))

        # 两种 stance 策略的对照
        print("\n---- stance 策略对照（同一批候选）----")
        policy_edges = {}
        for pol in ("strict", "origin"):
            edges, stats = collect_candidates(links, args.rule, pol, args.exclude_same_concept)
            policy_edges[pol] = edges
            print_counts("  policy=%-6s" % pol, edges)
        edges = policy_edges[args.stance_policy]
        _, stats = collect_candidates(links, args.rule, args.stance_policy, args.exclude_same_concept)
        print("规则命中: claim 等价类(>=2 evidence) %d 个 → 候选对 %d；shared 多挂 evidence %d 条 → 候选对 %d"
              % (stats.get("claim_classes", 0), stats.get("claim_pairs", 0),
                 stats.get("shared_multi_evidence", 0), stats.get("shared_pairs", 0)))
        if args.exclude_same_concept:
            print("已排除「两端概念名相同」的对: %d" % stats.get("skipped_same_concept", 0))
        report["stats"] = stats
        report["exclude_same_concept"] = bool(args.exclude_same_concept)

        by_rel = print_counts("\n候选边（去重后，本次将处理）", edges)
        report["candidates_total"] = len(edges)
        report["candidates_by_relation"] = dict(by_rel)
        report["candidates_by_policy"] = {
            pol: dict(collections.Counter(e["relation"] for e in ev)) for pol, ev in policy_edges.items()
        }
        report["same_concept_pairs"] = sum(1 for e in edges if e["same_concept"])

        # 候选边自身自检
        bad = [e for e in edges if e["source_id"] == e["target_id"]]
        print("自检 自环边: %d（应为 0）" % len(bad))
        eids = {r["eid"] for r in links}
        orphan = [e for e in edges if e["origin_id"] not in eids]
        print("自检 origin_id 不在活跃 evidence 中: %d（应为 0）" % len(orphan))

        if args.samples:
            print("\n---- 样本 %d 条（源概念 → 目标概念 / relation / confidence / origin_id）----" % args.samples)
            for e in edges[: args.samples]:
                print("  #%s %r → #%s %r | %s | conf=%s | origin_id=%s | directed=%s | rule=%s"
                      % (e["source_id"], e["source_concept"], e["target_id"], e["target_concept"],
                         e["relation"], e["confidence"], e["origin_id"], e["directed"], ",".join(e["dup_rules"])))
            report["samples"] = [
                {k: e[k] for k in ("source_id", "source_concept", "target_id", "target_concept",
                                   "relation", "confidence", "directed", "origin_id", "rule", "dup_rules")}
                for e in edges[: args.samples]
            ]

        pre_fp = snapshot_fingerprints(conn)
        report["fingerprints_before"] = pre_fp
        report["relations_rows_before"] = pre_fp["knowledge_relations"]["rows"]

        if not write:
            existing = existing_edge_ids(conn, has_cols)
            todo = [e for e in edges if edge_key(e) not in existing]
            print("\n[dry-run] 已存在（幂等命中）%d 条；待新增 %d 条" % (len(edges) - len(todo), len(todo)))
            print("[dry-run] 未写库。真写请加 --write（需 P0 迁移完成）。")
            report["would_insert"] = len(todo)
            report["existing_hits"] = len(edges) - len(todo)
        else:
            print("\n[write] 库 md5(前) = %s" % db_md5(db_path))
            existing = existing_edge_ids(conn, has_cols)
            added, skipped = 0, 0
            now = time.time()
            for e in edges:
                if edge_key(e) in existing:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO knowledge_relations"
                    " (source_id, target_id, relation, workspace_id, updated_at,"
                    "  provenance, confidence, directed, origin_id)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (e["source_id"], e["target_id"], e["relation"], e["workspace_id"], now,
                     e["provenance"], e["confidence"], e["directed"], e["origin_id"]),
                )
                existing.add(edge_key(e))
                added += 1
            conn.commit()
            print("[write] 新增 %d 条，幂等跳过 %d 条" % (added, skipped))
            report["inserted"] = added
            report["skipped_existing"] = skipped
            print("[write] 库 md5(后) = %s" % db_md5(db_path))

        # ---------------- 写后/统计后自检 ----------------
        post_fp = snapshot_fingerprints(conn)
        report["fingerprints_after"] = post_fp
        report["relations_rows_after"] = post_fp["knowledge_relations"]["rows"]
        print("\n---- 自检 ----")
        print("knowledge_relations 行数: %d → %d" % (pre_fp["knowledge_relations"]["rows"],
                                                     post_fp["knowledge_relations"]["rows"]))
        print("evidence          行数: %d → %d   | 长度校验和 %s → %s"
              % (pre_fp["evidence"]["rows"], post_fp["evidence"]["rows"],
                 pre_fp["evidence"]["len_sum"], post_fp["evidence"]["len_sum"]))
        print("evidence_source   行数: %d → %d   | 长度校验和 %s → %s"
              % (pre_fp["evidence_source"]["rows"], post_fp["evidence_source"]["rows"],
                 pre_fp["evidence_source"]["len_sum"], post_fp["evidence_source"]["len_sum"]))
        untouched = (pre_fp["evidence"] == post_fp["evidence"]
                     and pre_fp["evidence_source"] == post_fp["evidence_source"])
        print("evidence / evidence_source 未被改动: %s" % ("是" if untouched else "否！！"))
        report["evidence_untouched"] = bool(untouched)

        if has_cols:
            rows = conn.execute(
                "SELECT relation, directed, COUNT(*) n FROM knowledge_relations"
                " WHERE provenance=? AND deleted_at IS NULL GROUP BY relation, directed ORDER BY n DESC",
                (PROVENANCE,),
            ).fetchall()
            print("provenance='evidence' 的活跃边: %s" % ([dict(r) for r in rows] or "（无）"))
            report["evidence_edges_in_db"] = [dict(r) for r in rows]
            orphan_db = conn.execute(
                "SELECT COUNT(*) FROM knowledge_relations r LEFT JOIN evidence e ON e.id = r.origin_id"
                " WHERE r.provenance=? AND r.deleted_at IS NULL AND e.id IS NULL", (PROVENANCE,),
            ).fetchone()[0]
            dangling = conn.execute(
                "SELECT COUNT(*) FROM knowledge_relations r"
                " LEFT JOIN knowledge_items s ON s.id = r.source_id"
                " LEFT JOIN knowledge_items t ON t.id = r.target_id"
                " WHERE r.provenance=? AND r.deleted_at IS NULL AND (s.id IS NULL OR t.id IS NULL)",
                (PROVENANCE,),
            ).fetchone()[0]
            dup = conn.execute(
                "SELECT COUNT(*) FROM (SELECT source_id,target_id,relation,provenance,origin_id, COUNT(*) c"
                " FROM knowledge_relations WHERE provenance=? AND deleted_at IS NULL"
                " GROUP BY 1,2,3,4,5 HAVING c > 1)", (PROVENANCE,),
            ).fetchone()[0]
            print("自检 origin_id 无法 join 回 evidence: %d（应为 0）" % orphan_db)
            print("自检 悬空 source/target: %d（应为 0）" % dangling)
            print("自检 幂等键重复组: %d（应为 0）" % dup)
            report["verify_orphan_origin"] = orphan_db
            report["verify_dangling_endpoints"] = dangling
            report["verify_duplicate_keys"] = dup
        else:
            print("（缺元数据列，跳过 provenance 维度的写后自检）")

        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
            print("\n报告已写入 %s" % os.path.abspath(args.report_json))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
