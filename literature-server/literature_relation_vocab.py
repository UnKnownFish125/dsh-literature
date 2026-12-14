#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_relation_vocab.py — 知识关系「受控词表」与边元数据归一（P2）

单一事实源（single source of truth）：
  · 受控词表 6 词：支持 / 反驳 / 细化 / 依赖 / 替代 / 同义
  · 别名归一（英文/变体写法 → 6 个规范词）
  · 边元数据规则：provenance / directed / confidence

人读文档：同目录 RELATION_VOCAB.md（含义 + 使用示例 + 提取 prompt 片段）
写入落点：literature_domain.LiteratumStore._add_relation()

规则（与 task-6 一致）：
  · 词表内 6 词 = 「断言」（模型/人明确判断）→ directed=1
  · 词表外（「相关」「关联」「同源」等系统派生词，以及任何未知词）= 「提示」→ directed=0，
    仍然允许写入（向后兼容，绝不拒绝），provenance 一律归一为 'extracted'
  · confidence 取 payload 传入值，缺省 0.6（clamp 到 [0,1]）
"""

VOCAB_VERSION = "v1-20261002"

# ── 受控词表（断言）────────────────────────────────────────────────────────
CONTROLLED_RELATIONS = ("支持", "反驳", "细化", "依赖", "替代", "同义")
CONTROLLED_RELATION_SET = frozenset(CONTROLLED_RELATIONS)

# 系统派生词（非断言，来自向量 kNN / evidence 同源；仅作文档与提示用途，不拒绝）
SYSTEM_RELATIONS = ("相关", "关联", "同源")

# ── 元数据取值 ─────────────────────────────────────────────────────────────
DEFAULT_CONFIDENCE = 0.6
PROVENANCE_EXTRACTED = "extracted"
PROVENANCE_VALUES = ("similarity", "evidence", "extracted", "cooccur", "manual")


def _norm_key(value):
    """别名查表键：strip + 小写 + 空格/连字符 → 下划线（中文不受影响）。"""
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


# 别名组：canonical → (别名...)。英文别名大小写/空格/连字符不敏感。
_ALIAS_GROUPS = {
    "支持": ("support", "supports", "supported", "supporting", "赞成", "同意", "佐证"),
    "反驳": ("refute", "refutes", "refuted", "contradict", "contradicts", "contradicting",
             "contradiction", "oppose", "opposes", "opposed", "反对", "矛盾", "冲突"),
    "细化": ("refine", "refines", "refined", "refinement", "elaborate", "elaborates",
             "detail", "details", "specify", "specifies", "具体化", "补充", "展开"),
    "依赖": ("depend", "depends", "dependent", "depends_on", "depend_on", "requires",
             "require", "required", "prerequisite", "前提", "基于"),
    "替代": ("replace", "replaces", "replaced", "replacement", "substitute", "substitutes",
             "supersede", "supersedes", "取代", "替换", "代替"),
    "同义": ("synonym", "synonyms", "synonymous", "same_as", "equivalent", "equivalent_to",
             "等价", "相同", "一致"),
}

# 构建查表：原始写法 + 归一写法都进表
_ALIAS_MAP = {}
for _canon, _alts in _ALIAS_GROUPS.items():
    for _a in (_canon,) + tuple(_alts):
        _ALIAS_MAP[str(_a)] = _canon
        _ALIAS_MAP[_norm_key(_a)] = _canon


def normalize_relation(relation):
    """关系名归一：别名（支持/supports/support…）→ 6 个规范词之一。

    词表外的值（「相关」「同源」「关联」及未知词）原样返回（仅 strip），不丢弃、不改写，
    以保证历史与系统派生边的向后兼容。
    """
    name = str(relation if relation is not None else "").strip()
    if not name:
        return ""
    if name in CONTROLLED_RELATION_SET:
        return name
    return _ALIAS_MAP.get(name) or _ALIAS_MAP.get(_norm_key(name)) or name


def is_controlled(relation):
    """是否为词表内的「断言」关系（6 词之一，别名算）。"""
    return normalize_relation(relation) in CONTROLLED_RELATION_SET


def coerce_confidence(value, default=DEFAULT_CONFIDENCE):
    """confidence 归一：None/非法/NaN → default；数值 clamp 到 [0,1]。"""
    if value is None or isinstance(value, bool):
        return float(default)
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return float(default)
    if conf != conf:  # NaN
        return float(default)
    return max(0.0, min(1.0, conf))


def coerce_directed(value):
    """directed 归一为 0/1（接受 bool / 0/1 / '0'/'false'/'no' 等字符串）。"""
    if isinstance(value, str):
        return 0 if value.strip().lower() in ("", "0", "false", "no", "none") else 1
    return 1 if bool(value) else 0


def relation_metadata(relation, confidence=None, provenance=None, directed=None):
    """一条边的最终写入元数据。

    返回 {"relation", "provenance", "directed", "confidence"}：
      · relation   归一后的关系名（词表外原样）
      · provenance 缺省 'extracted'（仅接受 PROVENANCE_VALUES 内的值，否则回落缺省）
      · directed   词表内=1；词表外=0；payload 显式传 directed 时以 payload 为准
      · confidence payload 值，缺省 0.6，clamp [0,1]
    """
    name = normalize_relation(relation)
    prov = str(provenance if provenance is not None else "").strip()
    if prov not in PROVENANCE_VALUES:
        prov = PROVENANCE_EXTRACTED
    if directed is None:
        direct = 1 if name in CONTROLLED_RELATION_SET else 0
    else:
        direct = coerce_directed(directed)
    return {
        "relation": name,
        "provenance": prov,
        "directed": direct,
        "confidence": coerce_confidence(confidence),
    }
