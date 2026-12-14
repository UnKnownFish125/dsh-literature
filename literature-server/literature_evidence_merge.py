#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""literature_evidence_merge.py — 重复 evidence 合并（P6→P10）+ evidence 边集重写

合并键（P10，lead 裁决 2026-10-02）
==================================
**`(norm_claim(claim), stance)`** —— 同 claim **且** 同 stance 才算重复行；**不同 stance 一律保留
独立行**（与 P9 写入侧 `create_evidence` 的复用键口径对齐）。

P6 曾用 `norm_claim` 单键合并，把「同 claim 但立场相反」的行当重复行软删了——生产库
contradicting evidence 因此 1 → 0（`id=29` 'Naive full-context caching can paradoxically
increase latency.'，库里唯一的反驳样本，是数据资产）。P10 回滚该合并并改键。

三种步骤（`--step`）
====================
merge
    按 `(claim, stance)` 分组，每组选规范行（--canonical min-id 默认；另备 longest-text）：
      * 规范行当前是软删状态 → **复活**（deleted_at=NULL）
      * 组内非规范行当前是活跃状态 → **软删**（deleted_at=now，绝不硬删）
      * 被软删行的活跃挂载 → **重挂**到规范行（UPDATE evidence_source.evidence_id）
    基础行集合 = 活跃行 ∪ 带 `P6-merge←` 标记的软删行（后者是 P6 合并产物，必须重新评估；
    应用层自己软删的行不在此列，不会被复活）。

repartition（= merge + 历史挂载重归属）
    P6 把软删行的 evidence_source 直接改指到了「当时的规范行」，**原始归属行 id 已不在库里**。
    改键后这些挂载要回到「原归属行所在 (claim,stance) 类的规范行」，因此需要从 **P6 前的字节级
    备份**恢复 `evidence_source.id → 原 evidence_id` 映射：`--recover-from <备份路径>`
    （默认校验 md5 == P6 写前快照；并可选与 `/tmp/p6/prod.json` 的 moves 交叉校验）。
    没有 `--recover-from` 而库里又存在「标记指针 ≠ 新规范行」的行时，脚本**拒绝执行**（不猜）。

edges
    把活跃的 `provenance='evidence'` 边整体重写为重新推导的候选集：软删不在候选键里的旧边、
    插入缺失的边。推导逻辑**直接 import `literature_evidence_edges`**（口径唯一来源），
    默认 `rule=both`、`stance_policy=strict`。幂等：无差异则不发起事务。

安全约束
========
* 默认 **只统计不写**；必须显式 `--write`。
* 绝不 DELETE 任何 data 行：evidence / evidence_source / knowledge_relations 只 UPDATE。
* **note 冻结**（P10 起默认）：既不删除也不改写任何既有 note（`--update-notes` 才追加 P10 说明，
  且 `--freeze-note-ids` 里的 id 永不改写，缺省 20,39 = lead 指定留痕）。
  唯一例外：**新被本脚本软删的行**必须写 `P6-merge←#规范行` 标记——该标记是「可重新评估」的
  功能位（不是装饰），否则未来的键变更无法回溯这些行。
* **不动 evidence_fts**（全库无读取方，且已与 evidence 不同步，lead 裁决保留记录）。
* **不动 similarity 边**。
* `--write` 自动先做逻辑备份（sqlite backup API）+ 打印逻辑指纹；每步单事务 BEGIN IMMEDIATE。
* 不重启任何服务。

用法
====
  P=/opt/AstrBot/venv/bin/python3
  $P literature_evidence_merge.py --step merge                          # dry-run
  $P literature_evidence_merge.py --step repartition --recover-from <备份> --write
  $P literature_evidence_merge.py --step edges --write                   # 需 lead 批准后
  $P literature_evidence_merge.py --step all
"""

import argparse
import collections
import hashlib
import json
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import literature_evidence_edges as EEE  # noqa: E402  ← P1 的模块：口径唯一来源

norm_claim = EEE.norm_claim
DB_PATH = EEE.DB_PATH
BACKUP_DIR = os.path.join(os.path.dirname(DB_PATH), "backups")
MERGE_MARK = "P6-merge←"
FROZEN_NOTE_IDS = (20, 39)                        # lead 裁决：这两行的 note 是留痕，永不改写
P6_PRE_MD5 = "bd82c191a5d9186847289de175e7995b"   # P6 写入前的库 md5（备份校验用）
TABLES = ("evidence", "evidence_source", "knowledge_relations")


# ------------------------------------------------------------------ 基础工具

def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_claim_selftest():
    ref = lambda t: re.sub(r"\s+", " ", (t or "").strip()).lower()  # noqa: E731
    samples = ["", "  A  B ", "Prompt   caching\nreduces\tAPI costs.", "x", "  ", "多行\n\n换行  "]
    return all(norm_claim(s) == ref(s) for s in samples)


def connect_ro(db_path):
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def connect_rw(db_path):
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def snapshot(conn):
    out = {"rows": {}, "len_sum": {}}
    for t in TABLES:
        out["rows"][t] = conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
    for t, cols in (("evidence", ["claim", "stance", "evidence_text", "confidence"]),
                    ("evidence_source", ["evidence_id", "knowledge_item_id"])):
        expr = ", ".join("COALESCE(SUM(LENGTH(CAST(%s AS TEXT))),0)" % c for c in cols)
        out["len_sum"][t] = conn.execute("SELECT %s FROM %s" % (expr, t)).fetchone()[0]
    return out


def edge_counts(conn):
    rows = conn.execute(
        "SELECT COALESCE(provenance,'<null>') p, COUNT(*) n FROM knowledge_relations"
        " WHERE deleted_at IS NULL GROUP BY 1 ORDER BY n DESC").fetchall()
    phys = conn.execute(
        "SELECT COALESCE(provenance,'<null>') p, COUNT(*) n FROM knowledge_relations"
        " GROUP BY 1 ORDER BY n DESC").fetchall()
    return {"active": {r["p"]: r["n"] for r in rows},
            "active_total": sum(r["n"] for r in rows),
            "physical": {r["p"]: r["n"] for r in phys},
            "physical_total": sum(r["n"] for r in phys),
            "active_evidence_softdeleted": conn.execute(
                "SELECT COUNT(*) FROM knowledge_relations WHERE provenance='evidence'"
                " AND deleted_at IS NOT NULL").fetchone()[0]}


def do_backup(db_path, backup_dir, tag=""):
    os.makedirs(backup_dir, exist_ok=True)
    dst = os.path.join(backup_dir, "%s.bak-p10merge-%s%s"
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


def backup_fingerprint(path):
    """逻辑指纹。注意：sqlite backup API 是逻辑复制，备份文件 md5 通常 ≠ 源文件 md5。"""
    conn = connect_ro(path)
    try:
        return snapshot(conn)
    finally:
        conn.close()


# ------------------------------------------------------------------ 恢复映射

def load_recover_map(backup_path, expect_md5, conn, cross_check=""):
    """从 P6 前的备份恢复 `evidence_source.id → 原 evidence_id`（+ 校验）。"""
    got = md5_file(backup_path)
    if expect_md5 and got != expect_md5:
        raise SystemExit("REFUSED: 备份 md5 %s != 期望 %s" % (got, expect_md5))
    b = connect_ro(backup_path)
    try:
        back = {r["id"]: (r["evidence_id"], r["knowledge_item_id"]) for r in b.execute(
            "SELECT id, evidence_id, knowledge_item_id FROM evidence_source")}
    finally:
        b.close()
    cur = {r["id"]: (r["evidence_id"], r["knowledge_item_id"]) for r in conn.execute(
        "SELECT id, evidence_id, knowledge_item_id FROM evidence_source")}
    if set(back) != set(cur):
        raise SystemExit("REFUSED: 当前 evidence_source 行 id 集合与备份不同（%d vs %d）"
                         % (len(cur), len(back)))
    bad = [i for i in cur if cur[i][1] != back[i][1]]
    if bad:
        raise SystemExit("REFUSED: 这些 evidence_source 的知识点与备份不一致: %s" % bad)
    info = {"backup": backup_path, "backup_md5": got, "es_rows": len(back)}
    if cross_check and os.path.exists(cross_check):
        rep = json.load(open(cross_check, encoding="utf-8"))
        moves = (rep.get("merge_plan") or {}).get("moves") or []
        mism = [m for m in moves if back.get(m["es_id"]) != (m["from_eid"], m["kid"])]
        info["cross_check"] = {"report": cross_check, "moves": len(moves),
                               "mismatch": mism[:5], "ok": not mism}
        if mism:
            raise SystemExit("REFUSED: %s 的 moves 与备份不一致: %s" % (cross_check, mism[:3]))
    return {i: back[i][0] for i in back}, info


# ------------------------------------------------------------------ step merge

def active_links(conn):
    return [dict(r) for r in conn.execute(
        """
        SELECT es.id AS es_id, es.evidence_id AS eid, es.knowledge_item_id AS kid
        FROM evidence_source es
        JOIN evidence e ON e.id = es.evidence_id
        JOIN knowledge_items k ON k.id = es.knowledge_item_id
        WHERE es.deleted_at IS NULL AND e.deleted_at IS NULL
          AND k.deleted_at IS NULL AND k.archived = 0
        ORDER BY es.evidence_id, es.id""")]


def class_key(row):
    return (norm_claim(row["claim"]), row["stance"])


def build_plan(conn, canonical_policy="min-id", recover=None, recover_info=None,
               update_notes=False, freeze_note_ids=FROZEN_NOTE_IDS):
    rows = [dict(r) for r in conn.execute(
        "SELECT id, claim, stance, confidence, evidence_text, note, deleted_at, created_at"
        " FROM evidence WHERE deleted_at IS NULL OR note LIKE ? ORDER BY id",
        (MERGE_MARK + "%",))]
    classes = collections.defaultdict(list)
    for r in rows:
        classes[class_key(r)].append(r)

    links = active_links(conn)
    link_by_eid = collections.defaultdict(list)
    for l in links:
        link_by_eid[l["eid"]].append(l)
    active_pair = {(l["eid"], l["kid"]) for l in links}
    kid_of = collections.defaultdict(set)
    for l in links:
        kid_of[l["eid"]].add(l["kid"])

    plan = {"classes": [], "revives": [], "soft_deletes": [], "keep_deleted": [],
            "moves": [], "collisions": [], "blocked": [], "note_updates": [],
            "note_proposal": [], "n_rows_base": len(rows), "n_links_active": len(links)}
    canon_of = {}
    for key, members in classes.items():
        if canonical_policy == "longest-text":
            canon = sorted(members, key=lambda r: (-len(r["evidence_text"] or ""), r["id"]))[0]
        else:
            canon = min(members, key=lambda r: r["id"])
        ids = sorted(m["id"] for m in members)
        for m in members:
            canon_of[m["id"]] = canon["id"]
        plan["classes"].append({
            "claim_head": key[0][:110], "claim_len": len(key[0]), "stance": key[1],
            "ids": ids, "canonical": canon["id"], "canonical_stance": canon["stance"],
            "canonical_active": canon["deleted_at"] is None,
            "kids": {str(m["id"]): sorted(kid_of.get(m["id"], [])) for m in members}})

        for m in members:
            is_canon = m["id"] == canon["id"]
            if is_canon and m["deleted_at"] is not None:
                plan["revives"].append({"eid": m["id"], "stance": m["stance"],
                                        "claim_head": key[0][:80], "note": m["note"] or ""})
            elif not is_canon and m["deleted_at"] is None:
                note = m["note"] or ""
                marker = "%s#%d" % (MERGE_MARK, canon["id"])
                plan["soft_deletes"].append(
                    {"eid": m["id"], "into": canon["id"], "stance": m["stance"],
                     "note_before": note,
                     "note_after": (note + " | " + marker) if note else marker})
            elif not is_canon and m["deleted_at"] is not None:
                ptr = re.search(re.escape(MERGE_MARK) + r"#(\d+)", m["note"] or "")
                ptr = int(ptr.group(1)) if ptr else None
                plan["keep_deleted"].append({"eid": m["id"], "into": canon["id"], "marker_ptr": ptr})
                if ptr is not None and ptr != canon["id"] and recover is None:
                    plan["blocked"].append({"eid": m["id"], "marker_ptr": ptr,
                                            "canonical": canon["id"]})

        if recover is None:
            for d in [x for x in plan["soft_deletes"] if x["into"] == canon["id"]]:
                for l in link_by_eid.get(d["eid"], []):
                    _append_move(plan, l["es_id"], d["eid"], canon["id"], l["kid"],
                                 active_pair, "merge")
        _propose_notes(plan, members, canon, ids, update_notes, freeze_note_ids)

    if recover is not None:
        planned = set()
        for es_id, orig_eid in sorted(recover.items()):
            if orig_eid not in canon_of:
                plan["blocked"].append({"es_id": es_id, "orig_eid": orig_eid,
                                        "reason": "原归属行不在可评估集合里"})
                continue
            target = canon_of[orig_eid]
            cur_row = conn.execute("SELECT evidence_id, knowledge_item_id, deleted_at"
                                   " FROM evidence_source WHERE id=?", (es_id,)).fetchone()
            if cur_row["deleted_at"] is not None:
                continue
            if cur_row["evidence_id"] != target:
                coll = ((target, cur_row["knowledge_item_id"]) in active_pair
                        or (target, cur_row["knowledge_item_id"]) in planned)
                planned.add((target, cur_row["knowledge_item_id"]))
                plan["moves"].append({"es_id": es_id, "from_eid": cur_row["evidence_id"],
                                      "to_eid": target, "kid": cur_row["knowledge_item_id"],
                                      "source": "recover", "collision": coll})
                if coll:
                    plan["collisions"].append({"es_id": es_id, "kid": cur_row["knowledge_item_id"],
                                               "to_eid": target})

    plan["classes"].sort(key=lambda c: c["ids"][0])
    by_claim = collections.defaultdict(set)
    for r in rows:
        by_claim[norm_claim(r["claim"])].add(r["stance"])
    plan["stance_divergent_claims"] = [
        {"claim_head": k[:110], "stances": sorted(v)} for k, v in by_claim.items() if len(v) > 1]
    plan["n_classes"] = len(classes)
    plan["n_active_before"] = conn.execute(
        "SELECT COUNT(*) FROM evidence WHERE deleted_at IS NULL").fetchone()[0]
    plan["n_active_after"] = len(classes)
    plan["n_softdeleted_after"] = plan["n_rows_base"] - len(classes)
    plan["kid_set_before"] = sorted({l["kid"] for l in links})
    plan["recover_info"] = recover_info or None
    return plan, rows, links


def _append_move(plan, es_id, from_eid, to_eid, kid, active_pair, source):
    coll = ((to_eid, kid) in active_pair
            or any(m["to_eid"] == to_eid and m["kid"] == kid for m in plan["moves"]))
    plan["moves"].append({"es_id": es_id, "from_eid": from_eid, "to_eid": to_eid,
                          "kid": kid, "source": source, "collision": coll})
    if coll:
        plan["collisions"].append({"es_id": es_id, "kid": kid, "to_eid": to_eid})


def _propose_notes(plan, members, canon, ids, update_notes, freeze_note_ids):
    """append-only note 方案。默认**不写**（lead P10 要求 note 保持不变），只打印建议。"""
    clause_merge = "merged %d rows (%s)" % (len(ids), ",".join(str(i) for i in ids))
    for m in members:
        if m["id"] in freeze_note_ids:
            continue
        note = m["note"] or ""
        add = []
        is_canon = m["id"] == canon["id"]
        if is_canon and m["deleted_at"] is not None:
            add.append("P10: unmerged (key=(claim,stance))")
        if is_canon and len(ids) >= 2 and clause_merge not in note:
            add.append("P10: " + clause_merge)
        elif is_canon and len(ids) == 1 and "merged " in note:
            add.append("P10: stands alone under key=(claim,stance)")
        if not is_canon and m["deleted_at"] is not None:
            marker = "%s#%d" % (MERGE_MARK, canon["id"])
            if marker not in note:
                add.append("P10: re-merged into #%d" % canon["id"])
        if not add:
            continue
        after = (note + " | " + " | ".join(add)) if note else " | ".join(add)
        plan["note_proposal"].append({"eid": m["id"], "before": note, "after": after,
                                      "active_after": is_canon})
        if update_notes:
            plan["note_updates"].append({"eid": m["id"], "before": note, "after": after})


def print_plan(plan, args):
    print("合并键: (norm_claim(claim), stance) —— 同 claim 同 stance 才合并；不同 stance 一律独立")
    print("norm_claim 自检（与内联参考实现逐样本一致）: %s" % norm_claim_selftest())
    print("规范行选择: %s | note 策略: %s"
          % (args.canonical,
             "追加 P10 说明（--update-notes）" if args.update_notes
             else "冻结既有 note；仅新软删行写 P6-merge 标记"))
    if plan["recover_info"]:
        ri = plan["recover_info"]
        extra = ""
        if ri.get("cross_check"):
            extra = "；与 %s 的 %d 条 moves 交叉校验: %s" % (
                ri["cross_check"]["report"], ri["cross_check"]["moves"],
                "一致" if ri["cross_check"]["ok"] else "不一致")
        print("挂载恢复源: %s (md5 %s, %d 行)%s"
              % (ri["backup"], ri["backup_md5"], ri["es_rows"], extra))
    print("\n可评估行集合: %d 条（活跃 ∪ P6 合并产物）→ %d 个 (claim,stance) 类"
          % (plan["n_rows_base"], plan["n_classes"]))
    print("活跃 evidence: %d → %d；软删: %d → %d"
          % (plan["n_active_before"], plan["n_active_after"],
             plan["n_rows_base"] - plan["n_active_before"], plan["n_softdeleted_after"]))
    print("动作: 复活 %d | 新软删 %d | 挂载重归属 %d | note 改写 %d"
          % (len(plan["revives"]), len(plan["soft_deletes"]), len(plan["moves"]),
             len(plan["note_updates"])))
    multi = [c for c in plan["classes"] if len(c["ids"]) > 1]
    print("\n---- 多成员类（同 claim 同 stance 合并）%d 个 ----" % len(multi))
    for c in multi:
        print("  %d 条 → 规范行 #%d | stance=%s | ids=%s" % (len(c["ids"]), c["canonical"],
                                                          c["stance"], c["ids"]))
        print("      claim: %s" % c["claim_head"])
    if plan["revives"]:
        print("\n---- 复活 %d 条（P6 误合并；按新键应独立或应作规范行）----" % len(plan["revives"]))
        for r in plan["revives"]:
            print("  #%-3d stance=%-12s 原 note=%r | %s"
                  % (r["eid"], r["stance"], r["note"], r["claim_head"][:66]))
    if plan["soft_deletes"]:
        print("\n---- 新软删（活跃的非规范行）%d 条 ----" % len(plan["soft_deletes"]))
        for d in plan["soft_deletes"]:
            print("  #%d → #%d" % (d["eid"], d["into"]))
    if plan["keep_deleted"]:
        print("\n---- 保持软删 %d 条：" % len(plan["keep_deleted"])
              + ", ".join("#%d→#%d" % (k["eid"], k["into"]) for k in plan["keep_deleted"]))
        stale = [k for k in plan["keep_deleted"] if k["marker_ptr"] != k["into"]]
        if stale:
            print("  ⚠ 标记指针过期（note 里的指针 ≠ 新规范行）: "
                  + ", ".join("#%d(note→#%s, 实际→#%d)" % (k["eid"], k["marker_ptr"], k["into"])
                              for k in stale))
    if plan["moves"]:
        print("\n---- 挂载重归属 %d 行 ----" % len(plan["moves"]))
        for m in plan["moves"]:
            print("  evidence_source#%d: evidence %s → %d (知识点 #%d) [%s]%s"
                  % (m["es_id"], m["from_eid"], m["to_eid"], m["kid"], m["source"],
                     "  ⚠ 撞已有挂载" if m["collision"] else ""))
    if plan["blocked"]:
        print("\n⛔ 需要 --recover-from 才能确定归属（P6 已把原始归属改掉，当前库推不出来）:")
        for b in plan["blocked"][:10]:
            print("  %s" % b)
    if plan["note_proposal"]:
        print("\n---- note 建议（append-only；%s）----"
              % ("已写入" if args.update_notes else "**未写**，等 lead 裁决"))
        for n in plan["note_proposal"]:
            print("  #%-3d 当前: %r" % (n["eid"], n["before"]))
            print("       建议: %r" % n["after"])
    div = plan.get("stance_divergent_claims") or []
    if div:
        print("\n---- 观察：同 claim 但 stance 不同（新键下各自独立成行）%d 个 claim ----" % len(div))
        for d in div:
            print("  %s | %s" % (d["stances"], d["claim_head"]))


def apply_plan(conn, plan, now=None):
    now = now or time.time()
    revived = moved = deleted = noted = 0
    for r in plan["revives"]:
        cur = conn.execute(
            "UPDATE evidence SET deleted_at=NULL, updated_at=?"
            " WHERE id=? AND deleted_at IS NOT NULL", (now, r["eid"]))
        revived += cur.rowcount
    for m in plan["moves"]:
        cur = conn.execute(
            "UPDATE evidence_source SET evidence_id=? WHERE id=? AND evidence_id=? AND deleted_at IS NULL",
            (m["to_eid"], m["es_id"], m["from_eid"]))
        moved += cur.rowcount
    for d in plan["soft_deletes"]:
        cur = conn.execute(
            "UPDATE evidence SET deleted_at=?, updated_at=?, note=? WHERE id=? AND deleted_at IS NULL",
            (now, now, d["note_after"], d["eid"]))
        deleted += cur.rowcount
    for n in plan["note_updates"]:
        cur = conn.execute(
            "UPDATE evidence SET note=?, updated_at=? WHERE id=? AND COALESCE(note,'')<>?",
            (n["after"], now, n["eid"], n["after"]))
        noted += cur.rowcount
    return {"revived": revived, "moved": moved, "soft_deleted": deleted, "notes_written": noted}


def _canon_for(conn, claim, stance):
    key = (norm_claim(claim), stance)
    best = None
    for r in conn.execute("SELECT id, claim, stance FROM evidence WHERE deleted_at IS NULL"):
        if class_key(dict(r)) == key and (best is None or r["id"] < best):
            best = r["id"]
    return best


def verify_merge(conn, before_snap, plan, recover=None):
    snap = snapshot(conn)
    soft_ids = [r[0] for r in conn.execute(
        "SELECT id FROM evidence WHERE deleted_at IS NOT NULL ORDER BY id")]
    active = [dict(r) for r in conn.execute(
        "SELECT id, claim, stance, note, deleted_at FROM evidence WHERE deleted_at IS NULL")]
    links = active_links(conn)
    per_e = collections.Counter(l["eid"] for l in links)
    kids_after = sorted({l["kid"] for l in links})
    dup_keys = {k: v for k, v in collections.Counter(class_key(r) for r in active).items() if v > 1}
    res = {
        "snapshot_after": snap,
        "hard_deleted_evidence_rows": before_snap["rows"]["evidence"] - snap["rows"]["evidence"],
        "hard_deleted_source_rows": before_snap["rows"]["evidence_source"] - snap["rows"]["evidence_source"],
        "active_evidence": len(active),
        "soft_deleted_ids": soft_ids,
        "duplicate_class_keys_among_active": {str(k): v for k, v in dup_keys.items()},
        "contradicting_active": sum(1 for r in active if r["stance"] == "contradicting"),
        "active_links": len(links),
        "active_links_distinct_pairs": len({(l["eid"], l["kid"]) for l in links}),
        "kids_before": plan["kid_set_before"], "kids_after": kids_after,
        "kid_set_unchanged": sorted(plan["kid_set_before"]) == kids_after,
        "links_on_softdeleted_evidence": conn.execute(
            "SELECT COUNT(*) FROM evidence_source es JOIN evidence e ON e.id=es.evidence_id"
            " WHERE es.deleted_at IS NULL AND e.deleted_at IS NOT NULL").fetchone()[0],
        "shared_multi_evidence": sum(1 for v in per_e.values() if v >= 2),
        "shared_kid_dist": dict(sorted(collections.Counter(per_e.values()).items())),
        "active_rows": {r["id"]: {"stance": r["stance"], "note": r["note"]} for r in active},
        "evidence_fts_rows": conn.execute("SELECT COUNT(*) FROM evidence_fts").fetchone()[0],
    }
    if recover is not None:
        wrong = []
        for es_id, orig_eid in recover.items():
            row = conn.execute("SELECT evidence_id, deleted_at FROM evidence_source WHERE id=?",
                               (es_id,)).fetchone()
            if row["deleted_at"] is not None:
                continue
            r2 = conn.execute("SELECT claim, stance FROM evidence WHERE id=?", (orig_eid,)).fetchone()
            if r2 is None:
                continue
            want = _canon_for(conn, r2["claim"], r2["stance"])
            if row["evidence_id"] != want:
                wrong.append({"es_id": es_id, "orig_eid": orig_eid,
                              "now": row["evidence_id"], "want": want})
        res["link_reattribution_wrong"] = wrong
    return res


def step_merge(conn, args, report, write, db_path):
    before = snapshot(conn)
    print("\n" + "=" * 78)
    print("STEP %s  (mode=%s, canonical=%s)" % (args.step, "write" if write else "dry-run",
                                              args.canonical))
    print("=" * 78)
    recover = recover_info = None
    if args.recover_from:
        recover, recover_info = load_recover_map(
            args.recover_from, args.expect_backup_md5, conn, args.cross_check_report)
        print("已加载挂载恢复映射: %d 行（备份 md5 %s）" % (len(recover), recover_info["backup_md5"]))
    plan, _rows, _links = build_plan(conn, args.canonical, recover, recover_info,
                                    args.update_notes, tuple(args.freeze_note_ids))
    print_plan(plan, args)
    report["merge_plan"] = {k: v for k, v in plan.items() if k != "note_proposal"}
    report["note_proposal"] = plan["note_proposal"]
    needs_recovery = bool(plan["blocked"]) and recover is None
    would_write = bool(plan["revives"] or plan["soft_deletes"] or plan["moves"]
                       or plan["note_updates"])
    if needs_recovery and would_write:
        print("\nREFUSED: %d 处挂载需要 --recover-from 才能确定归属，且本次计划**要写库**；"
              "拒绝在未恢复归属的状态下写入。\n        正解：--step repartition --recover-from <P6 前备份>"
              % len(plan["blocked"]))
        report["merge"] = {"refused": "needs_recover_from", "blocked": plan["blocked"][:5]}
        return 4
    if needs_recovery and not would_write:
        # 计划为空 = 不写任何行 ⇒ 无误写风险；但历史归属可能仍是 P6 的旧指向，必须显式提示
        print("\n⚠ 注意: %d 条软删行的 note 标记指针 ≠ 新规范行（note 冻结导致），"
              "本次计划为空、不会写库；\n        若怀疑历史挂载归属，请跑 "
              "--step repartition --recover-from <P6 前备份> 复核。" % len(plan["blocked"]))
    if not write:
        print("\n[dry-run] step %s 未写库。" % args.step)
        report["merge"] = {"dry_run": True, "revives": len(plan["revives"]),
                           "soft_deletes": len(plan["soft_deletes"]),
                           "moves": len(plan["moves"]),
                           "note_updates": len(plan["note_updates"])}
        return 0
    if plan["collisions"] and not args.allow_collisions:
        print("\nREFUSED: 重挂会造出 %d 条重复活跃挂载；确认可加 --allow-collisions。"
              % len(plan["collisions"]))
        return 3
    if not (plan["revives"] or plan["soft_deletes"] or plan["moves"] or plan["note_updates"]):
        print("\n[write] 计划为空 —— 库已符合 (claim,stance) 键（幂等：未发起任何事务）。")
        print("[write] 库未被改动，md5 = %s" % report["md5_before"])
        report["merge"] = {"changed": False, "idempotent_noop": True}
        return 0
    if not args.no_auto_backup:
        dst = do_backup(db_path, args.backup_dir, "-merge")
        md5b = md5_file(dst)
        bfp = backup_fingerprint(dst)
        same = (bfp["rows"] == before["rows"] and bfp["len_sum"] == before["len_sum"])
        print("\n[write] 自动备份: %s" % dst)
        print("[write] 备份文件 md5: %s（逻辑复制，与源文件 md5 不同属正常）" % md5b)
        print("[write] 备份逻辑指纹 == 写入前: %s → %s" % ("是" if same else "否！！", bfp["rows"]))
        report["merge_backup"] = {"path": dst, "md5": md5b,
                                  "logical_fingerprint_matches": bool(same)}
    conn.execute("BEGIN IMMEDIATE")
    try:
        ch = apply_plan(conn, plan)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print("[write] 复活 %d 条；挂载重归属 %d 行；新软删 %d 条；note 改写 %d 条"
          % (ch["revived"], ch["moved"], ch["soft_deleted"], ch["notes_written"]))
    v = verify_merge(conn, before, plan, recover)
    report["merge"] = {"changed": True, **ch, "verify": v}
    print("\n---- step %s 自检 ----" % args.step)
    print("活跃 evidence: %d（期望 %d）| 软删 %d 条: %s"
          % (v["active_evidence"], plan["n_active_after"], len(v["soft_deleted_ids"]),
             v["soft_deleted_ids"]))
    print("硬删 evidence 行: %d（须 0）| 硬删 evidence_source 行: %d（须 0）"
          % (v["hard_deleted_evidence_rows"], v["hard_deleted_source_rows"]))
    print("不变量 —— 活跃行中 (claim,stance) 重复的类: %d（须 0）%s"
          % (len(v["duplicate_class_keys_among_active"]),
             list(v["duplicate_class_keys_among_active"])[:3]))
    print("活跃 contradicting 行: %d 条" % v["contradicting_active"])
    print("活跃挂载 %d 行 / 唯一对 %d（须相等）| 指向已软删 evidence 的挂载: %d（须 0）"
          % (v["active_links"], v["active_links_distinct_pairs"],
             v["links_on_softdeleted_evidence"]))
    print("知识点覆盖集合: %d → %d，完全一致: %s"
          % (len(v["kids_before"]), len(v["kids_after"]), "是" if v["kid_set_unchanged"] else "否！！"))
    print("多挂 evidence: %d 条 | 分布 %s" % (v["shared_multi_evidence"], v["shared_kid_dist"]))
    if recover is not None:
        print("挂载归属复核（按备份原归属重算全部 %d 行）: 错误 %d 行（须 0）"
              % (len(recover), len(v["link_reattribution_wrong"])))
    print("evidence_fts 行数: %d（本脚本未动）" % v["evidence_fts_rows"])
    p2, _, _ = build_plan(conn, args.canonical, recover, recover_info,
                          args.update_notes, tuple(args.freeze_note_ids))
    print("幂等自证: 重算计划 → 复活 %d / 新软删 %d / 重归属 %d / note %d"
          % (len(p2["revives"]), len(p2["soft_deletes"]), len(p2["moves"]),
             len(p2["note_updates"])))
    report["merge"]["idempotent_plan_after"] = {
        "revives": len(p2["revives"]), "soft_deletes": len(p2["soft_deletes"]),
        "moves": len(p2["moves"]), "note_updates": len(p2["note_updates"])}
    return 0


# ------------------------------------------------------------------ step edges

def build_edge_plan(conn, rule="both", stance_policy="strict"):
    cols = EEE.relations_columns(conn)
    has_cols = set(EEE.NEEDED_COLUMNS).issubset(cols)
    links = EEE.load_links(conn)
    candidates, stats = EEE.collect_candidates(links, rule, stance_policy)
    existing = EEE.existing_edge_ids(conn, has_cols)
    cand_keys = {EEE.edge_key(e) for e in candidates}
    stale = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, relation, origin_id FROM knowledge_relations"
        " WHERE provenance=? AND deleted_at IS NULL", (EEE.PROVENANCE,))
        if (r["source_id"], r["target_id"], r["relation"], EEE.PROVENANCE, r["origin_id"]) not in cand_keys]
    missing = [e for e in candidates if EEE.edge_key(e) not in existing]
    return {"rule": rule, "stance_policy": stance_policy, "has_metadata_columns": has_cols,
            "links": len(links), "stats": stats,
            "candidates": candidates, "candidates_n": len(candidates),
            "stale": stale, "stale_n": len(stale),
            "missing": missing, "missing_n": len(missing),
            "existing_hits": len(candidates) - len(missing),
            "candidates_by_relation": dict(collections.Counter(e["relation"] for e in candidates)),
            "candidates_by_rule": dict(collections.Counter(",".join(e["dup_rules"]) for e in candidates))}


def edge_label(conn, e):
    def concept(kid):
        r = conn.execute("SELECT concept FROM knowledge_items WHERE id=?", (kid,)).fetchone()
        return r["concept"] if r else "?"
    return "%s(#%s) → %s(#%s) | %s | origin=%s" % (
        concept(e["source_id"]), e["source_id"], concept(e["target_id"]), e["target_id"],
        e.get("relation"), e.get("origin_id"))


def apply_edge_plan(conn, ep, now=None):
    now = now or time.time()
    soft = 0
    for r in ep["stale"]:
        cur = conn.execute(
            "UPDATE knowledge_relations SET deleted_at=?, updated_at=?"
            " WHERE id=? AND deleted_at IS NULL", (now, now, r["id"]))
        soft += cur.rowcount
    added = 0
    for e in ep["missing"]:
        conn.execute(
            "INSERT INTO knowledge_relations"
            " (source_id, target_id, relation, workspace_id, updated_at,"
            "  provenance, confidence, directed, origin_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (e["source_id"], e["target_id"], e["relation"], e["workspace_id"], now,
             e["provenance"], e["confidence"], e["directed"], e["origin_id"]))
        added += 1
    return {"soft_deleted": soft, "inserted": added}


def verify_edges(conn):
    act = edge_counts(conn)
    ev_rows = [dict(r) for r in conn.execute(
        "SELECT id, source_id, target_id, relation, directed, origin_id FROM knowledge_relations"
        " WHERE provenance='evidence' AND deleted_at IS NULL")]
    pair_rel = collections.defaultdict(set)
    pair_cnt = collections.Counter()
    for r in ev_rows:
        p = (min(r["source_id"], r["target_id"]), max(r["source_id"], r["target_id"]))
        pair_rel[p].add(r["relation"])
        pair_cnt[p] += 1
    return {
        "active": act["active"], "active_total": act["active_total"],
        "physical_total": act["physical_total"],
        "active_evidence_edges": len(ev_rows),
        "active_evidence_softdeleted": act["active_evidence_softdeleted"],
        "evidence_by_relation": dict(collections.Counter(r["relation"] for r in ev_rows)),
        "conflicting_pairs": {str(p): sorted(v) for p, v in pair_rel.items() if len(v) > 1},
        "pairs_with_multiple_evidence_edges": {str(p): c for p, c in pair_cnt.items() if c > 1},
        "self_loops": sum(1 for r in ev_rows if r["source_id"] == r["target_id"]),
        "origin_on_softdeleted": conn.execute(
            "SELECT COUNT(*) FROM knowledge_relations r JOIN evidence e ON e.id=r.origin_id"
            " WHERE r.provenance='evidence' AND r.deleted_at IS NULL AND e.deleted_at IS NOT NULL"
        ).fetchone()[0],
        "origin_orphan": conn.execute(
            "SELECT COUNT(*) FROM knowledge_relations r LEFT JOIN evidence e ON e.id=r.origin_id"
            " WHERE r.provenance='evidence' AND r.deleted_at IS NULL AND e.id IS NULL").fetchone()[0],
        "dangling_endpoints": conn.execute(
            "SELECT COUNT(*) FROM knowledge_relations r"
            " LEFT JOIN knowledge_items s ON s.id=r.source_id"
            " LEFT JOIN knowledge_items t ON t.id=r.target_id"
            " WHERE r.provenance='evidence' AND r.deleted_at IS NULL AND (s.id IS NULL OR t.id IS NULL)"
        ).fetchone()[0],
        "idempotent_key_dups": conn.execute(
            "SELECT COUNT(*) FROM (SELECT source_id,target_id,relation,provenance,origin_id,COUNT(*) c"
            " FROM knowledge_relations WHERE provenance='evidence' AND deleted_at IS NULL"
            " GROUP BY 1,2,3,4,5 HAVING c>1)").fetchone()[0],
    }


def step_edges(conn, args, report, write):
    print("\n" + "=" * 78)
    print("STEP edges  (mode=%s, rule=%s, stance_policy=strict，逻辑 import"
          " literature_evidence_edges)" % ("write" if write else "dry-run", args.rule))
    print("=" * 78)
    ep = build_edge_plan(conn, args.rule)
    before = edge_counts(conn)
    print("元数据四列齐备: %s | 活跃挂载 %d 行" % (ep["has_metadata_columns"], ep["links"]))
    print("推导规则命中: %s" % ep["stats"])
    print("候选边: %d 条 %s（规则来源 %s）"
          % (ep["candidates_n"], ep["candidates_by_relation"], ep["candidates_by_rule"]))
    print("需软删的旧 evidence 边: %d 条 | 需新增: %d 条（幂等命中已存在 %d 条）"
          % (ep["stale_n"], ep["missing_n"], ep["existing_hits"]))
    print("当前活跃边: %s（合计 %d）| 物理行数 %d"
          % (before["active"], before["active_total"], before["physical_total"]))
    if ep["stale"]:
        print("\n---- 需软删的旧边 %d 条（不再被新候选集覆盖）----" % ep["stale_n"])
        for r in ep["stale"][:args.edge_detail]:
            print("  #%d %s" % (r["id"], edge_label(conn, r)))
    if ep["missing"]:
        print("\n---- 需新增 %d 条 ----" % ep["missing_n"])
        for e in ep["missing"][:args.edge_detail]:
            print("  %s" % edge_label(conn, e))
    report["edge_plan"] = {k: v for k, v in ep.items() if k != "candidates"} | {
        "stale_ids": [r["id"] for r in ep["stale"]],
        "stale_labels": [edge_label(conn, r) for r in ep["stale"]],
        "missing_labels": [edge_label(conn, e) for e in ep["missing"]]}
    if not write:
        print("\n[dry-run] step edges 未写库。真写加 --write（需 lead 批准）。")
        report["edges"] = {"dry_run": True, "would_soft_delete": ep["stale_n"],
                           "would_insert": ep["missing_n"]}
        return 0
    if not ep["has_metadata_columns"]:
        print("\nREFUSED: knowledge_relations 缺元数据列。")
        return 2
    if not ep["stale"] and not ep["missing"]:
        print("\n[write] 计划为空 —— 边集已是最新（幂等：未发起任何事务）。")
        report["edges"] = {"changed": False, "idempotent_noop": True}
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        ch = apply_edge_plan(conn, ep)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print("[write] 软删旧 evidence 边 %d 条；新增 %d 条" % (ch["soft_deleted"], ch["inserted"]))
    v = verify_edges(conn)
    report["edges"] = {"changed": True, **ch, "verify": v}
    print("\n---- step edges 自检 ----")
    print("活跃边合计 %d（= 306 similarity + %d evidence）| 物理 %d"
          % (v["active_total"], v["active_evidence_edges"], v["physical_total"]))
    print("矛盾标签节点对: %d（须 0）| 同对多条 evidence 边: %d（须 0）"
          % (len(v["conflicting_pairs"]), len(v["pairs_with_multiple_evidence_edges"])))
    print("origin_id 指向已软删 evidence: %d（须 0）| origin 悬空: %d（须 0）| 悬空端点: %d（须 0）"
          % (v["origin_on_softdeleted"], v["origin_orphan"], v["dangling_endpoints"]))
    ep2 = build_edge_plan(conn, args.rule)
    print("幂等自证: 重算计划 → 待软删 %d / 待新增 %d" % (ep2["stale_n"], ep2["missing_n"]))
    report["edges"]["idempotent_plan_after"] = {"stale": ep2["stale_n"], "missing": ep2["missing_n"]}
    return 0


# ------------------------------------------------------------------ main

def main(argv=None):
    ap = argparse.ArgumentParser(description="重复 evidence 合并（键=(claim,stance)）+ evidence 边集重写")
    ap.add_argument("--db", default=DB_PATH)
    ap.add_argument("--step", choices=["merge", "repartition", "edges", "all"], default="merge")
    ap.add_argument("--rule", choices=["shared", "claim", "both"], default="both",
                    help="edges 步的推导规则（默认 both）")
    ap.add_argument("--write", action="store_true", help="真正执行（缺省只统计）")
    ap.add_argument("--dry-run", action="store_true", help="显式只统计（默认行为）")
    ap.add_argument("--backup", action="store_true", help="只做备份后退出")
    ap.add_argument("--backup-dir", default="")
    ap.add_argument("--no-auto-backup", action="store_true")
    ap.add_argument("--canonical", choices=["min-id", "longest-text"], default="min-id")
    ap.add_argument("--recover-from", default="",
                    help="P6 前的字节级备份（用它恢复 evidence_source 的原始归属）")
    ap.add_argument("--expect-backup-md5", default=P6_PRE_MD5)
    ap.add_argument("--cross-check-report", default="/tmp/p6/prod.json")
    ap.add_argument("--update-notes", action="store_true",
                    help="追加 P10 说明到 note（缺省冻结既有 note，不写）")
    ap.add_argument("--freeze-note-ids", default=",".join(str(i) for i in FROZEN_NOTE_IDS),
                    help="这些 evidence id 的 note 永不改写（lead 指定留痕）")
    ap.add_argument("--allow-collisions", action="store_true")
    ap.add_argument("--edge-detail", type=int, default=40)
    ap.add_argument("--report-json", default="")
    args = ap.parse_args(argv)
    args.freeze_note_ids = [int(x) for x in str(args.freeze_note_ids).split(",")
                            if x.strip().isdigit()]

    db_path = os.path.abspath(args.db)
    if not args.backup_dir:
        args.backup_dir = os.path.join(os.path.dirname(db_path), "backups")
    if args.step == "repartition" and not args.recover_from:
        print("FATAL: --step repartition 需要 --recover-from <P6 前备份>（恢复挂载原始归属）")
        return 1
    write = args.write and not args.dry_run
    report = {"db": db_path, "step": args.step, "canonical_policy": args.canonical,
              "mode": "write" if write else "dry-run", "update_notes": bool(args.update_notes),
              "freeze_note_ids": args.freeze_note_ids,
              "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "script": os.path.abspath(__file__)}
    print("=" * 78)
    print("literature_evidence_merge.py  step=%s  mode=%s  canonical=%s  ts=%s"
          % (args.step, report["mode"], args.canonical, report["ts"]))
    print("db = %s" % db_path)
    print("=" * 78)
    if not os.path.exists(db_path):
        print("FATAL: 库不存在 %s" % db_path)
        return 1
    if args.backup:
        dst = do_backup(db_path, args.backup_dir, "-manual")
        print("备份: %s\nmd5: %s" % (dst, md5_file(dst)))
        return 0

    conn = connect_rw(db_path) if write else connect_ro(db_path)
    try:
        report["md5_before"] = md5_file(db_path)
        report["snapshot_before"] = snapshot(conn)
        report["edge_counts_before"] = edge_counts(conn)
        print("库 md5: %s" % report["md5_before"])
        print("行数: %s" % report["snapshot_before"]["rows"])
        rc = 0
        if args.step in ("merge", "repartition", "all"):
            rc = step_merge(conn, args, report, write, db_path) or rc
        if rc == 0 and args.step in ("edges", "all"):
            rc = step_edges(conn, args, report, write) or rc
        report["md5_after"] = md5_file(db_path)
        print("\n库 md5: 前 %s" % report["md5_before"])
        print("       后 %s%s" % (report["md5_after"],
                                 "（未变 = 无写入）" if report["md5_after"] == report["md5_before"] else ""))
        report["md5_unchanged"] = report["md5_after"] == report["md5_before"]
        report["edge_counts_after"] = edge_counts(conn)
        return rc
    finally:
        conn.close()
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
            print("报告已写入 %s" % os.path.abspath(args.report_json))


if __name__ == "__main__":
    sys.exit(main())
