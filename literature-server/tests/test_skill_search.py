#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技能检索回归测试（关键词给人 / 语义给 agent）。

覆盖 docs/skill-management-v1-design.md 的核心契约：
  · 关键词路确定性：完全名 > 前缀 > FTS > 标签；有 query 不命中就不返回
  · FTS5 语法安全：DOI / 引号 / 括号不能把检索打挂（历史 syntax error it）
  · 短查询（<3 字符）走 LIKE 兜底（trigram 覆盖不到）
  · 语义路只返回 visibility='model' 且 lifecycle='active' 的技能
  · k 服务端夹断 [1, MAX_K]
  · load 分层：默认 L1，L2 必须显式；缺 L1 时降级且不吐 YAML frontmatter
  · 向量 text_hash 变了标 stale（不重复嵌入没变的）

嵌入用假实现（朴素字符 hash 向量），**不联网**。
运行：cd literature-server && python3 -m unittest tests.test_skill_search -v
"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import literature_skill_schema as SS  # noqa: E402
import literature_skill_search as S  # noqa: E402

DIM = 32


def fake_embed(texts):
    """确定性假向量：按字符 hash 分桶 + L2 归一化。同一文本永远同向量。"""
    import math
    out = []
    for t in texts:
        v = [0.0] * DIM
        for ch in str(t or ""):
            v[ord(ch) % DIM] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / n for x in v])
    return out


class SkillSearchTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        conn = sqlite3.connect(self.db)
        SS.install_skill_schema(conn)
        conn.commit()
        conn.close()
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._orig_embed = S.embed_texts
        S.embed_texts = fake_embed
        self.now = time.time()

    def tearDown(self):
        S.embed_texts = self._orig_embed
        self.conn.close()
        self.tmp.cleanup()

    def add_skill(self, slug, *, title="", l0="", l1="", md="", visibility="model",
                  lifecycle="active", tags=(), category=None):
        """插一个技能 + 一个 active 版本 + 标签，返回 (skill_id, version_id)。"""
        sid = "sk-" + slug
        cur = self.conn.execute(
            "INSERT INTO skills (id, slug, title, description, scope, lifecycle, visibility,"
            " created_at, updated_at) VALUES (?,?,?,?,'global',?,?,?,?)",
            (sid, slug, title or slug, "", lifecycle, visibility, self.now, self.now))
        cur = self.conn.execute(
            "INSERT INTO skill_versions (skill_id, version, skill_md, summary_l0, overview_l1,"
            " created_at) VALUES (?,1,?,?,?,?)",
            (sid, md or ("# " + slug + "\n\n正文"), l0, l1, self.now))
        vid = cur.lastrowid
        self.conn.execute("UPDATE skills SET active_version_id=? WHERE id=?", (vid, sid))
        for t in tags:
            self.conn.execute("INSERT OR IGNORE INTO skill_tags (skill_id, tag) VALUES (?,?)", (sid, t))
        if category is not None:
            self.conn.execute("UPDATE skills SET category_id=? WHERE id=?", (category, sid))
        self.conn.commit()
        return sid, vid


class TestKeywordSearch(SkillSearchTestCase):
    def test_no_query_lists_all(self):
        self.add_skill("a"); self.add_skill("b")
        rows = S.keyword_search(self.conn, "", limit=10)
        self.assertEqual(2, len(rows))

    def test_exact_name_first(self):
        self.add_skill("pdf-locate")
        self.add_skill("pdf-locate-pro")
        self.add_skill("other")
        rows = S.keyword_search(self.conn, "pdf-locate", limit=5)
        self.assertEqual("pdf-locate", rows[0]["name"])
        self.assertEqual(0, rows[0]["tier"])           # 完全名

    def test_prefix_beats_fts(self):
        self.add_skill("antv-g2-chart")
        self.add_skill("x-antv-chart")
        rows = S.keyword_search(self.conn, "antv", limit=5)
        self.assertEqual("antv-g2-chart", rows[0]["name"])
        self.assertEqual(1, rows[0]["tier"])

    def test_no_match_returns_empty(self):
        self.add_skill("alpha")
        rows = S.keyword_search(self.conn, "zzzz-nope", limit=5)
        self.assertEqual([], rows)

    def test_tag_filter(self):
        self.add_skill("a", tags=["chart"])
        self.add_skill("b", tags=["other"])
        rows = S.keyword_search(self.conn, "", tag="chart", limit=10)
        self.assertEqual(["a"], [r["name"] for r in rows])

    def test_lifecycle_filter(self):
        self.add_skill("live", lifecycle="active")
        self.add_skill("dead", lifecycle="deprecated")
        rows = S.keyword_search(self.conn, "", lifecycle="active", limit=10)
        self.assertEqual(["live"], [r["name"] for r in rows])

    def test_query_prefers_apply_count_within_tier(self):
        self.add_skill("antv-a"); self.add_skill("antv-b")
        self.conn.execute(
            "INSERT INTO skill_usage_events (event_key, event_kind, skill_id, occurred_at, created_at)"
            " VALUES ('k1','apply','sk-antv-b',?,?)", (self.now, self.now))
        self.conn.commit()
        rows = S.keyword_search(self.conn, "antv", limit=5)
        self.assertEqual("antv-b", rows[0]["name"])


class TestFtsSyntaxSafety(SkillSearchTestCase):
    """历史教训：?q=<DOI> 直接把 FTS5 打挂（syntax error near "."）。"""

    def test_doi_query_does_not_crash(self):
        self.add_skill("paper-doi", l0="10.1016/j.acta.2023 相关")
        self.conn.execute("INSERT INTO skill_tags VALUES ('sk-paper-doi','10.1016/j.acta.2023')")
        S.rebuild_all(self.conn)
        rows = S.keyword_search(self.conn, "10.1016/j.acta.2023", limit=5)
        self.assertIsInstance(rows, list)

    def test_quotes_parens_star_do_not_crash(self):
        self.add_skill("x", l0="Ti2AlC 描述")
        S.rebuild_all(self.conn)
        for q in ['a" OR b', '(Ti,Sn)C', 'Ti2AlC*', '-', '*', '"']:
            self.assertIsInstance(S.keyword_search(self.conn, q, limit=5), list, q)

    def test_short_query_uses_like_fallback(self):
        self.add_skill("视觉化", title="图表", l0="柱状图 折线图")
        S.rebuild_all(self.conn)
        rows = S.keyword_search(self.conn, "图", limit=5)      # 1 字符：trigram 覆盖不到
        self.assertTrue(any(r["name"] == "视觉化" for r in rows))

    def test_chinese_three_char_hits_fts(self):
        self.add_skill("chart", title="图表可视化", l0="把数据画成图表")
        S.rebuild_all(self.conn)
        rows = S.keyword_search(self.conn, "可视化", limit=5)
        self.assertTrue(rows)


class TestSemanticSearch(SkillSearchTestCase):
    def setUp(self):
        super().setUp()
        self.add_skill("chart", title="图表", l0="把数据画成柱状图")
        self.add_skill("graphviz", title="关系图", l0="把关系画成网络图")
        self.add_skill("hidden", title="隐藏", l0="仅用户可见", visibility="user-only")
        self.add_skill("drafty", title="草稿", l0="草稿状态", lifecycle="draft")
        S.rebuild_all(self.conn)
        S.embed_pending(self.conn)

    def test_only_model_and_active_visible(self):
        r = S.semantic_search(self.conn, "画图", k=8)
        names = [x["name"] for x in r["results"]]
        self.assertIn("chart", names)
        self.assertNotIn("hidden", names)      # user-only
        self.assertNotIn("drafty", names)      # draft

    def test_k_is_clamped_server_side(self):
        r = S.semantic_search(self.conn, "画图", k=999)
        self.assertEqual(S.MAX_K, r["k"])
        # k=0/缺省 → 用 DEFAULT_K（不是 1）：语义检索不会因为传 0 就什么都不给
        r2 = S.semantic_search(self.conn, "画图", k=0)
        self.assertEqual(S.DEFAULT_K, r2["k"])

    def test_results_have_no_content_body(self):
        r = S.semantic_search(self.conn, "画图", k=5)
        for x in r["results"]:
            self.assertNotIn("skill_md", x)
            self.assertNotIn("content", x)
            self.assertLessEqual(len(x["l0"]), S.MAX_L0_CHARS)

    def test_empty_query_returns_nothing(self):
        self.assertEqual([], S.semantic_search(self.conn, "   ")["results"])

    def test_no_vectors_degrades_gracefully(self):
        c2 = sqlite3.connect(self.db)
        c2.row_factory = sqlite3.Row
        c2.execute("DELETE FROM skill_vectors")
        c2.commit()
        r = S.semantic_search(c2, "画图", k=5)
        self.assertEqual([], r["results"])
        self.assertIn("reason", r)
        c2.close()


class TestLoadLayering(SkillSearchTestCase):
    def setUp(self):
        super().setUp()
        self.sid, self.vid = self.add_skill(
            "demo", title="演示", l0="一句话摘要",
            l1="适用场景：xxx\n前置条件：无\n关键步骤：a;b\n产物：yyy",
            md="# Demo\n\n完整正文内容")
        S.rebuild_all(self.conn)

    def test_default_layer_is_l1(self):
        r = S.load_skill(self.conn, "demo")
        self.assertEqual("l1", r["layer"])
        self.assertIn("适用场景", r["content"])

    def test_l2_must_be_explicit(self):
        r = S.load_skill(self.conn, "demo", layer="l2")
        self.assertEqual("l2", r["layer"])
        self.assertIn("完整正文", r["content"])

    def test_l0_is_short(self):
        r = S.load_skill(self.conn, "demo", layer="l0")
        self.assertEqual("一句话摘要", r["content"])

    def test_missing_l1_degrades_without_frontmatter(self):
        self.add_skill("raw", md="---\nname: raw\ndescription: d\n---\n\n正文第一段")
        S.rebuild_all(self.conn)
        r = S.load_skill(self.conn, "raw", layer="l1")
        self.assertTrue(r["ok"])
        self.assertNotIn("---", r["content"][:20])
        self.assertIn("正文第一段", r["content"])
        self.assertIn("chars", r)

    def test_unknown_skill(self):
        r = S.load_skill(self.conn, "nope")
        self.assertFalse(r["ok"])

    def test_user_only_skill_rejected(self):
        self.add_skill("private", visibility="user-only")
        S.rebuild_all(self.conn)
        r = S.load_skill(self.conn, "private")
        self.assertFalse(r["ok"])
        self.assertIn("not model-invocable", r["error"])


class TestVectorLifecycle(SkillSearchTestCase):
    def test_sync_marks_stale_when_text_changes(self):
        sid, vid = self.add_skill("v", l0="旧摘要")
        S.rebuild_all(self.conn)
        self.conn.commit()
        S.embed_pending(self.conn)
        st = self.conn.execute("SELECT status FROM skill_vectors WHERE skill_version_id=?",
                               (vid,)).fetchone()[0]
        self.assertEqual("ok", st)

        self.conn.execute("UPDATE skill_versions SET summary_l0='新摘要' WHERE id=?", (vid,))
        self.conn.commit()
        S.sync_version(self.conn, vid)
        self.conn.commit()
        st2 = self.conn.execute("SELECT status FROM skill_vectors WHERE skill_version_id=?",
                                (vid,)).fetchone()[0]
        self.assertEqual("stale", st2)

class TestEmbedFailureNotSilent(SkillSearchTestCase):
    def test_embed_failure_marks_failed_with_reason(self):
        def boom(texts):
            raise RuntimeError("embedding down")
        S.embed_texts = boom
        sid, vid = self.add_skill("f", l0="x")
        S.rebuild_all(self.conn)
        out = S.embed_pending(self.conn)
        self.assertEqual(1, out["failed"])
        row = self.conn.execute(
            "SELECT status, error FROM skill_vectors WHERE skill_version_id=?", (vid,)).fetchone()
        self.assertEqual("failed", row[0])
        self.assertIn("embedding down", row[1])


if __name__ == "__main__":
    unittest.main()
