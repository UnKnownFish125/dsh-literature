#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作区隔离回归测试（fail-closed）。

覆盖 2026-10 修的那批漏洞：
  - 空 workspace_id 曾等于「不加过滤」→ 任何人都能读全库
  - 证据不校验文档同区 → 可把别区证据挂到本区文档
  - 分类 parent 可自环 / 成祖先环
  - 分类父类可跨工作区

约定：每个测试用独立临时库，绝不碰 data/literature.db。
运行：cd literature-server && python3 -m unittest tests.test_isolation -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from literature_domain import (  # noqa: E402
    DomainError, NotFoundError, PermissionDenied, LiteratumStore, install_schema,
)

W1 = "ws-1"
W2 = "ws-2"


class IsolationTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "t.db")
        conn = sqlite3.connect(self.db)
        install_schema(conn)
        conn.commit()
        conn.close()
        self.store = LiteratumStore(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    # ---- 夹具 ----
    def _doc(self, ws=W1, title="论文A"):
        return self.store.create_document({"title": title, "workspace_id": ws})

    def _evidence(self, doc_id, ws=W1, claim="断言"):
        return self.store.create_evidence({"claim": claim, "doc_id": doc_id, "workspace_id": ws})


class TestEmptyWorkspaceRejected(IsolationTestCase):
    """空 workspace 必须拒绝（fail-closed），而不是「空 = 全部」。"""

    def test_get_document_empty_ws_raises(self):
        d = self._doc()
        with self.assertRaises(DomainError):
            self.store.get_document(d["id"], workspace_id="")

    def test_update_document_empty_ws_raises(self):
        d = self._doc()
        with self.assertRaises(DomainError):
            self.store.update_document(d["id"], {"title": "x"}, workspace_id="")

    def test_delete_document_empty_ws_raises(self):
        d = self._doc()
        with self.assertRaises(DomainError):
            self.store.soft_delete_document(d["id"], workspace_id="")

    def test_get_evidence_empty_ws_raises(self):
        d = self._doc()
        ev = self._evidence(d["id"])
        with self.assertRaises(DomainError):
            self.store.get_evidence(ev["id"], workspace_id="")

    def test_get_category_empty_ws_raises(self):
        cat = self.store.create_category({"name": "类目", "workspace_id": W1})
        with self.assertRaises(DomainError):
            self.store.get_category(cat["id"], workspace_id="")

    def test_get_knowledge_item_empty_ws_raises(self):
        k = self.store.create_knowledge_item({"concept": "概念", "workspace_id": W1})
        with self.assertRaises(DomainError):
            self.store.get_knowledge_item(k["id"], workspace_id="")

    def test_create_evidence_empty_ws_raises(self):
        d = self._doc()
        with self.assertRaises(DomainError):
            self.store.create_evidence({"claim": "c", "doc_id": d["id"], "workspace_id": ""})


class TestCrossWorkspaceRejected(IsolationTestCase):
    """跨区读写必须拒绝；读返回 NotFound（不泄露存在性），写返回 PermissionDenied。"""

    def test_read_other_workspace_document_not_found(self):
        d = self._doc(ws=W1)
        with self.assertRaises(NotFoundError):
            self.store.get_document(d["id"], workspace_id=W2)

    def test_write_other_workspace_document_denied(self):
        d = self._doc(ws=W1)
        with self.assertRaises(PermissionDenied):
            self.store.update_document(d["id"], {"title": "hack"}, workspace_id=W2)

    def test_delete_other_workspace_document_denied(self):
        d = self._doc(ws=W1)
        with self.assertRaises(PermissionDenied):
            self.store.soft_delete_document(d["id"], workspace_id=W2)

    def test_read_other_workspace_evidence_not_found(self):
        d = self._doc(ws=W1)
        ev = self._evidence(d["id"], ws=W1)
        with self.assertRaises(NotFoundError):
            self.store.get_evidence(ev["id"], workspace_id=W2)

    def test_write_other_workspace_evidence_denied(self):
        d = self._doc(ws=W1)
        ev = self._evidence(d["id"], ws=W1)
        with self.assertRaises(PermissionDenied):
            self.store.update_evidence(ev["id"], {"claim": "x"}, workspace_id=W2)

    def test_read_other_workspace_category_not_found(self):
        cat = self.store.create_category({"name": "c", "workspace_id": W1})
        with self.assertRaises(NotFoundError):
            self.store.get_category(cat["id"], workspace_id=W2)

    def test_write_other_workspace_knowledge_denied(self):
        k = self.store.create_knowledge_item({"concept": "概念", "workspace_id": W1})
        with self.assertRaises(PermissionDenied):
            self.store.update_knowledge_item(k["id"], {"concept": "改了"}, workspace_id=W2)

    def test_same_workspace_still_readable(self):
        d = self._doc(ws=W1)
        self.assertEqual("论文A", self.store.get_document(d["id"], workspace_id=W1)["title"])


class TestEvidenceMustMatchDocumentWorkspace(IsolationTestCase):
    """证据必须与文档同区。"""

    def test_evidence_cross_workspace_doc_denied(self):
        d = self._doc(ws=W1)
        with self.assertRaises(PermissionDenied):
            self.store.create_evidence({"claim": "x", "doc_id": d["id"], "workspace_id": W2})

    def test_evidence_same_workspace_ok(self):
        d = self._doc(ws=W1)
        ev = self._evidence(d["id"], ws=W1)
        self.assertEqual(d["id"], ev["doc_id"])


class TestCategoryCycle(IsolationTestCase):
    """分类不能自环，也不能成祖先环。"""

    def test_self_parent_rejected(self):
        cat = self.store.create_category({"name": "a", "workspace_id": W1})
        with self.assertRaises(DomainError):
            self.store.update_category(cat["id"], {"parent_id": cat["id"]}, workspace_id=W1)

    def test_ancestor_cycle_rejected(self):
        b = self.store.create_category({"name": "b", "workspace_id": W1})
        a = self.store.create_category({"name": "a", "workspace_id": W1, "parent_id": b["id"]})
        with self.assertRaises(DomainError):
            self.store.update_category(b["id"], {"parent_id": a["id"]}, workspace_id=W1)

    def test_valid_reparent_ok(self):
        b = self.store.create_category({"name": "b", "workspace_id": W1})
        a = self.store.create_category({"name": "a", "workspace_id": W1})
        got = self.store.update_category(a["id"], {"parent_id": b["id"]}, workspace_id=W1)
        self.assertEqual(b["id"], got["parent_id"])

    def test_cross_workspace_parent_rejected(self):
        p = self.store.create_category({"name": "p", "workspace_id": W2})
        c = self.store.create_category({"name": "c", "workspace_id": W1})
        with self.assertRaises(PermissionDenied):
            self.store.update_category(c["id"], {"parent_id": p["id"]}, workspace_id=W1)


class TestGraphScopedToWorkspace(IsolationTestCase):
    """图谱只返回本区节点与边（bias 除外）。"""

    def test_graph_has_edges_within_workspace(self):
        k1 = self.store.create_knowledge_item({"concept": "甲", "workspace_id": W1})["id"]
        k2 = self.store.create_knowledge_item({"concept": "乙", "workspace_id": W1})["id"]
        self.store.update_knowledge_item(
            k1, {"relations": [{"source": k1, "target": k2, "relation": "相关"}]}, workspace_id=W1)
        g = self.store.graph(workspace_id=W1)
        self.assertEqual(2, len(g["nodes"]))
        self.assertEqual(1, len(g["edges"]))

    def test_graph_does_not_leak_other_workspace_edges(self):
        a1 = self.store.create_knowledge_item({"concept": "甲", "workspace_id": W1})["id"]
        a2 = self.store.create_knowledge_item({"concept": "乙", "workspace_id": W1})["id"]
        self.store.update_knowledge_item(
            a1, {"relations": [{"source": a1, "target": a2, "relation": "相关"}]}, workspace_id=W1)
        b1 = self.store.create_knowledge_item({"concept": "丙", "workspace_id": W2})["id"]
        b2 = self.store.create_knowledge_item({"concept": "丁", "workspace_id": W2})["id"]
        self.store.update_knowledge_item(
            b1, {"relations": [{"source": b1, "target": b2, "relation": "相关"}]}, workspace_id=W2)
        g2 = self.store.graph(workspace_id=W2)
        self.assertEqual(2, len(g2["nodes"]))
        self.assertEqual(1, len(g2["edges"]))
        self.assertNotIn(a1, {n["id"] for n in g2["nodes"]})


if __name__ == "__main__":
    unittest.main()
