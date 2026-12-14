#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""认识演进链的「/tmp 被清理」回退测试。

事故：2026-12-14 发现 /tmp/p28、/tmp/p30 被系统清空 →
      /chains 与 /propositions 全部返回 0（meta 为空时 _build 直接 return None）。

修法：
  · _load_assertion_meta() 从 DB 的 lit_propositions 回退（命题元数据早已落库）
  · chain_pairs.json 迁到持久数据目录（_DATA_DIR），/tmp 只作历史回退

运行：cd literature-server && python3 -m unittest tests.test_chain_fallback -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import literature_chain_routes as C  # noqa: E402


class TestChainFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE lit_propositions (
              id INTEGER PRIMARY KEY,
              prop_key TEXT, canonical TEXT, polarity TEXT,
              branch TEXT, judge_mode TEXT, subject_terms TEXT,
              conditions_json TEXT, difficulty TEXT, status TEXT,
              rule_version TEXT, created_at REAL
            );
            CREATE TABLE lit_prop_evidence (
              id INTEGER PRIMARY KEY,
              proposition_id INTEGER, document_id INTEGER,
              verdict TEXT, quote TEXT, reason TEXT, judged_by TEXT, frozen INTEGER
            );
        """)
        conn.execute(
            "INSERT INTO lit_propositions (id, prop_key, canonical, polarity, branch,"
            " judge_mode, status, created_at) VALUES (1,'a#1','甲命题','positive','W1',"
            " 'conditional','active',0)")
        conn.execute(
            "INSERT INTO lit_propositions (id, prop_key, canonical, polarity, branch,"
            " judge_mode, status, created_at) VALUES (2,'a#2','乙命题','negative','W2',"
            " 'conditional','active',0)")
        conn.execute(
            "INSERT INTO lit_prop_evidence (proposition_id, document_id, verdict, quote,"
            " reason, judged_by, frozen) VALUES (1, 7, 'supports', '原文片段', '理由', 'm', 1)")
        conn.execute(
            "INSERT INTO lit_prop_evidence (proposition_id, document_id, verdict, quote,"
            " reason, judged_by, frozen) VALUES (2, 7, 'refutes', '原文片段2', '理由2', 'm', 1)")
        conn.commit()
        conn.close()

        self._saved = (C.PROD_DB, C.ASSERTIONS, C.AUDIT, C.PAIRS_CANDIDATES, C.PAIRS)
        C.PROD_DB = self.db
        C.ASSERTIONS = os.path.join(self.tmp.name, "does-not-exist.json")
        C.AUDIT = os.path.join(self.tmp.name, "does-not-exist-audit.json")
        self.pairs_file = os.path.join(self.tmp.name, "chain_pairs.json")
        json.dump({"chains": [{"chain_id": "c1", "from": "a#1", "to": "a#2",
                               "topic": "旧→新", "scope_note": ""}]},
                  open(self.pairs_file, "w", encoding="utf-8"), ensure_ascii=False)
        C.PAIRS_CANDIDATES = (self.pairs_file,
                              os.path.join(self.tmp.name, "missing-tmp.json"))
        C.PAIRS = C._pairs_path()
        C._CACHE.update(at=0, data=None, props=None, ws=None)

    def tearDown(self):
        C.PROD_DB, C.ASSERTIONS, C.AUDIT, C.PAIRS_CANDIDATES, C.PAIRS = self._saved
        self.tmp.cleanup()

    def test_meta_falls_back_to_db_when_files_gone(self):
        meta = C._load_assertion_meta()
        self.assertIn("a#1", meta)
        self.assertEqual("甲命题", meta["a#1"]["canonical"])
        self.assertEqual("W1", meta["a#1"]["branch"])
        self.assertEqual("positive", meta["a#1"]["polarity"])

    def test_pairs_path_prefers_persistent_location(self):
        self.assertEqual(self.pairs_file, C._pairs_path())

    def test_chains_rebuild_with_db_meta(self):
        chains, props = C._build("")
        self.assertIsNotNone(chains)
        self.assertEqual(2, len(props))
        self.assertEqual(1, len(chains))
        ch = chains[0]
        self.assertEqual("a#1", ch["from_belief"]["assertion_id"])
        self.assertEqual("a#2", ch["to_belief"]["assertion_id"])
        self.assertGreaterEqual(len(ch["transitions"]), 1)

    def test_no_data_returns_none_gracefully(self):
        # 元数据也没有（空库）→ _build 返回 (None, None)，路由给 source=none 而不是 500
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM lit_propositions")
        conn.commit()
        conn.close()
        C._CACHE.update(at=0, data=None, props=None, ws=None)   # 清 TTL 缓存
        chains, props = C._build("")
        self.assertIsNone(chains)
        self.assertIsNone(props)


if __name__ == "__main__":
    unittest.main()
