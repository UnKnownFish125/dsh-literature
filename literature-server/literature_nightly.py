#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
literature_nightly.py — literature 夜间加工管线（v1.1 第 2 步）

时机：凌晨 03:30（deepmemory 03:00 错峰；由 systemd timer 调度，Persistent=true 跨天补跑）
模型：deepseek-v4-flash（DeepSeek 官方 API）
流程：读文献(documents) → LLM 拆证据(claim+原文摘录+锚点) → LLM 提炼知识(单一性) → 向量化入库 → 关联
产出：evidence（doc_id+锚点，无锚点不入库）/ knowledge_items（library 默认 runtime，bias 不可归档）
"""

import json
import os
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from literature_domain import LiteratumStore, DomainError, install_schema  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "data", "literature.db")
CREDENTIALS = ["/www/dsh/home/.credentials.yaml"]

# P7（2026-10-02）修复：max_tokens 太小 → 提取全空。
# 实测：`deepseek-v4-flash` 现在被路由到 **推理模型** `deepseek-flash`，回复里先产生
# `reasoning_content`（思考 token 也计入 max_tokens）。原值 1024 会被思考吃光，`content`
# 返回空串 ⇒ llm_chat 返回 {"error":"empty response"} ⇒ 夜间 job 静默 0 产出。
# 证据：evidence 表最后一条 created_at = 2026-09-12，此后每天 03:30 的 timer 都在空转。
# 取值实测（同一份真实文献 #3、同一个新 prompt、各 5 次）：
#   max_tokens=1024 → content 空、finish_reason=length（线上原状，20 天空转）
#   max_tokens=4096 → 静默失败 1/5（reasoning_tokens 吃满 4096，content 为空）
#   max_tokens=8192 → 0/5 失败，reasoning 实测 1143~5659（均值 2680）
#   4096 + reasoning_effort=low → 仍失败 1/5（reasoning 偶发冲到 3047），且会改变模型行为
# P17（2026-10-10）：8192 对**长篇材料学论文**不够——实测 doc#6（69,714 字符正文）
#   返回 "empty response (finish=length reasoning_tokens=8192 completion_tokens=8192)"，
#   推理把预算吃光、正文为空 ⇒ 0 条证据；提到 32768 后 doc#6/doc#17 各稳定产出 10 条。
#   故取 32768：仍只抬高上限，不动模型、不动 reasoning_effort、不改任何既有要求。
MAX_TOKENS = 32768

# P21：知识归属库白名单（客户端侧校验，防模型给出无法识别的值）。
# 注意服务端 `literature_domain.create_knowledge_item` 自己还有一道校验；
# matsci/maxphase 由 P20 扩白名单后服务端才接受——本列表只用于「模型答的值认不认」。
KNOWLEDGE_LIBRARIES = ("bias", "core", "eco", "project", "runtime", "matsci", "maxphase")


def _credentials_map():
    for cand in CREDENTIALS:
        if os.path.isfile(cand):
            try:
                import yaml as _yaml
                doc = _yaml.safe_load(open(cand, encoding="utf-8"))
                return (doc.get("refs") or doc) or {}
            except Exception:
                continue
    return {}


def llm_chat(prompt, model=None, system=None, api_key=None):
    """DeepSeek 官方 API（deepseek-v4-flash）。返回 {"content":...} 或 {"error":...}。"""
    model = model or "deepseek-v4-flash"
    creds = _credentials_map()
    key = api_key or creds.get("DEEPSEEK_API_KEY") or ""
    if not key:
        return {"error": "no api key (refs.DEEPSEEK_API_KEY)"}
    url = "https://api.deepseek.com/v1/chat/completions"
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    body = {"model": model, "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0.2}
    chain = []
    if model:
        chain.append(model)
    for m in ("deepseek-v4-flash",):
        if m not in chain:
            chain.append(m)
    last_err = None
    for m in chain:
        body["model"] = m
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
            if content:
                return {"content": content, "model": m}
            # P7：诊断增强——空回复最常见的两种原因是「思考 token 吃光 max_tokens」和「被截断」，
            # 把 finish_reason / 思考 token 数带出来，避免下次又只能看到光秃秃的 empty response。
            _ch = (data.get("choices") or [{}])[0]
            _det = ((data.get("usage") or {}).get("completion_tokens_details") or {})
            return {"error": "empty response (model=%s finish=%s reasoning_tokens=%s completion_tokens=%s max_tokens=%s)"
                             % (m, _ch.get("finish_reason"), _det.get("reasoning_tokens"),
                                (data.get("usage") or {}).get("completion_tokens"), MAX_TOKENS)}
        except Exception as exc:
            last_err = str(exc)[:200]
    return {"error": last_err or "all models failed"}


def extract_json(text):
    """从 LLM 输出提取 JSON（容忍 markdown 围栏）。"""
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else s
        if s.endswith("```"):
            s = s.rsplit("```", 1)[0]
        s = s.strip()
    try:
        return json.loads(s)
    except Exception:
        # 尝试截取首个 [ 或 { 到末尾
        for start_ch, end_ch in (("[", "]"), ("{", "}")):
            a, b = s.find(start_ch), s.rfind(end_ch)
            if a >= 0 and b > a:
                try:
                    return json.loads(s[a:b + 1])
                except Exception:
                    continue
    return None


def process_document(store, doc):
    """单篇文献：LLM 拆证据 + 提炼知识 → 入库。"""
    doc_id = doc["id"]
    workspace_id = doc["workspace_id"] or ""
    title = doc["title"] or ""
    text = doc.get("full_text") or ""
    if not text.strip():
        return {"doc_id": doc_id, "skipped": "no text"}

    # 1) 拆证据
    # ── P7（2026-10-02）增补：显式要求「冲突证据」+ 6 词受控关系词表 ──────────────
    # 为什么改：真库 53 条 evidence 里 contradicting 只有 1 条（1.9%），而「反驳」是断言层
    #   信息量最大的边。根因在提取端——旧 prompt 只**列出**了 stance 的三种取值，从没要求
    #   模型主动去找冲突，模型于是只挑支持性主张。下面两段（【增补 A】【增补 B】）是纯增补，
    #   原有 4 句要求**逐字保留**，输出 schema 只加**可选**字段。
    # 词表来源（单一事实源）：/www/dsh-literature-deploy/literature-server/literature_relation_vocab.py
    #   CONTROLLED_RELATIONS = 支持/反驳/细化/依赖/替代/同义；人读文档同目录 RELATION_VOCAB.md（§2 词表 / §5 片段）。
    # 向后兼容：新增的 relation 字段是可选的；本函数下游只读 claim/evidence_text/chapter_anchor/stance
    #   四个键，多出来的键被忽略；stance 的合法值集合与回落逻辑（下方 create_evidence 调用处）均未改动。
    res = llm_chat(
        "以下是文献内容。请拆出其中的论证性主张（evidence），每条约含 claim(主张)、"
        "evidence_text(原文摘录,必须能在原文定位)、chapter_anchor(章节/段落标识,如无则空)、"
        "stance(supporting/contradicting/contextual)。\n"
        "要求：evidence_text 必须是原文逐字摘录；无明确来源位置的主张不要输出；返回 JSON 数组。\n"
        "【增补 A · 必须先做的一遍扫描：冲突证据是必须单独提取的一类】\n"
        "在提取其它主张之前，先通读全文，找出所有属于下列三类的内容；每一条都必须**单独成为一条**\n"
        "evidence（不许并入 supporting，不许因为它是「作者的局限陈述」就跳过），并把 stance 标为 contradicting：\n"
        "  A1 反例 / 否定性结果 / 结论冲突：与既有知识、常识、或该文档自身其它主张相矛盾或结论相反的陈述，\n"
        "     例如「并未观察到提升」「复现失败」「反而更慢/更贵/更不稳定」「在 X 上无效」。\n"
        "  A2 限定条件 / 边界收缩：适用范围的收缩，例如「仅在 X 条件下成立」「当 Y 时不适用」\n"
        "     「收益随 Z 衰减」「上限为 N」「不适用于长尾场景」。\n"
        "  A3 批评 / 失败案例 / 不成立的消融 / 作者点名的局限与威胁。\n"
        "  正例（照此写法）：原文「naive full-context caching … can paradoxically increase latency」\n"
        "    ⇒ {\"claim\":\"Naive full-context caching can paradoxically increase latency.\",\n"
        "       \"evidence_text\":\"<原文逐字摘录>\",\"chapter_anchor\":\"<章节/段落>\","
        "\"stance\":\"contradicting\",\"relation\":\"反驳\"}\n"
        "  反例（错误做法）：把这句改标成 supporting；或认为「这只是原文的一个局限」而不提取；"
        "或把 contradicting 理解成「语气负面」而在没有冲突时乱标。\n"
        "  判据：contradicting 表示**主张之间存在冲突、否定、或边界收缩**，与措辞是否负面无关。\n"
        "【增补 B · 每条 evidence 另给一个 relation 字段，只能取自 6 词受控词表】\n"
        "  词表（含方向约定与示例，完整版见 "
        "/www/dsh-literature-deploy/literature-server/RELATION_VOCAB.md）：\n"
        "    支持 = A 为 B 提供正面证据；反驳 = A 与 B 结论冲突；细化 = A 是 B 的更具体/更受限版本；\n"
        "    依赖 = A 以 B 为前提；替代 = A 可以替换 B；同义 = A 与 B 语义等价。\n"
        "  本步骤里 A = 这条 claim，B = 该 claim 所针对的文档主题/既有结论；方向恒为 A→B。\n"
        "  stance 与 relation 必须自洽：contradicting ⇒ relation=\"反驳\"；supporting ⇒ relation=\"支持\"；\n"
        "  纯背景/方法/数据描述且无所针对时 stance=contextual，relation 可留空字符串。\n"
        "  relation 拿不准就留空，但**不得**因为拿不准就把 contradicting 降级成 supporting/contextual。\n"
        "文献标题：" + title + "\n文献内容：" + text[:4000],
        system="你是文献证据提取器：只输出 JSON 数组，不要解释。每条 {\"claim\":\"\",\"evidence_text\":\"\",\"chapter_anchor\":\"\",\"stance\":\"\"}"
               "（增补：每条可另带可选字段 relation，取值只能是 支持|反驳|细化|依赖|替代|同义 之一或空字符串；"
               "stance 仍只能是 supporting|contradicting|contextual）"
               "特别注意：与其它主张相矛盾、构成限定条件、或属于反例/失败案例的证据，必须单独成条并标 stance=contradicting。",
    )
    if res.get("error"):
        return {"doc_id": doc_id, "error": res["error"]}
    items = extract_json(res.get("content", ""))
    if not isinstance(items, list):
        items = []
    # 水位线：P5 的复用改造让 create_evidence 可能返回「库里已存在的旧行」，
    # 只有 id 大于调用前的最大值才算真正新增。查不到就报 None（不瞎报数）。
    try:
        with store._connect() as _conn:
            _r = _conn.execute("SELECT COALESCE(MAX(id),0) FROM evidence").fetchone()
        _max_eid_before = int(_r[0]) if _r is not None else 0
    except Exception:
        _max_eid_before = None
    ev_ids = []
    # P7 增补：只做**观测**统计（stance / relation 分布），不新增任何库写入、不改判定逻辑。
    # 目的：夜间 job 的 JSON 输出会进 journal，第二天可直接看 contradicting 是否真的长出来了。
    stance_counts = {}
    relation_counts = {}
    # P9（task-16）：同文本、不同立场的证据现在会**独立落行**（P5 的复用键已从 claim 单项
    # 改为 (claim, stance) 两项）。这里显式消费 create_evidence 的 stance_conflict 回报，
    # 让"这份文档里出现了与库中相反立场"这件事在 journal 里可见，而不是被静默吸收。
    stance_conflict_count = 0
    for it in items[:10]:
        claim = str(it.get("claim") or "").strip()
        ev_text = str(it.get("evidence_text") or "").strip()
        anchor = str(it.get("chapter_anchor") or "").strip()
        if not claim or not ev_text:
            continue
        _st = str(it.get("stance") or "").strip()
        stance_counts[_st or "(empty)"] = stance_counts.get(_st or "(empty)", 0) + 1
        _rel = str(it.get("relation") or "").strip()
        relation_counts[_rel or "(empty)"] = relation_counts.get(_rel or "(empty)", 0) + 1
        # 无锚点证据不入库（v1.1：锚点可定位是硬要求）
        try:
            ev = store.create_evidence({
                "claim": claim, "evidence_text": ev_text,
                "chapter_anchor": anchor, "doc_id": doc_id,
                "stance": it.get("stance") if it.get("stance") in ("supporting", "contradicting", "contextual") else "contextual",
                "workspace_id": workspace_id,
            })
            ev_ids.append(ev["id"])
            if ev.get("stance_conflict") and not ev.get("reused"):
                # 库中已存在同文本、**不同立场**的行 ⇒ 本次请求作为独立新行落库（两立场都保住）。
                # 只统计"因立场分歧而新建"的次数（复用时也带 conflict 标记，但那是既有事实，
                # 每次夜间重跑都计数会虚高）。只计数，不拦截、不改判定逻辑。
                stance_conflict_count += 1
        except DomainError:
            continue
    # P5（task-11）把 create_evidence 改成「claim 归一化后相同则复用既有行」之后，
    # 同一文档内两句等价 claim 会返回**同一个 id**，ev_ids 出现重复 ⇒ 计数虚高。
    # 更普遍的是「复用了库里已有的旧 id」：此时 id 各不相同，但也没有新增行。
    # 因此保留旧字段 evidence_added（=涉及到的不同 evidence 行数，口径与历史一致），
    # 另加 evidence_new（=按水位线判断真正新插入的行数），journal 里以 evidence_new 为准。
    ev_ids = list(dict.fromkeys(ev_ids))
    evidence_new = (sum(1 for i in ev_ids if isinstance(i, int) and i > _max_eid_before)
                    if _max_eid_before is not None else None)
    return {"doc_id": doc_id, "evidence_added": len(ev_ids), "evidence_new": evidence_new,
            "evidence_ids": ev_ids,
            "stance_counts": stance_counts, "relation_counts": relation_counts,
            "stance_conflict_count": stance_conflict_count}


def process_evidence_to_knowledge(store, ev, default_library="runtime", force_library="", classify=True):
    """单条证据：LLM 提炼知识（单一性：一条一件事）+ **按条目判定归属库**（P21）。

    归属库由提炼模型逐条判断（用户裁定：分类粒度 = 知识条目，不是文档）：
      `matsci`   通用材料学（去掉具体相名后仍成立的知识）
      `maxphase` MAX 相专属（必须点名具体相/晶须/MAX 相现象）
    `force_library` 非空 ⇒ 跳过判断、整批强制进该库；`default_library` 是判不出来时的兜底。
    """
    claim = ev["claim"]
    ev_text = (ev["evidence_text"] or "")[:500]
    workspace_id = ev["workspace_id"] or ""
    if classify and not force_library:
        ask = (
            "从以下证据提炼一条知识。要求：concept(概念名,简洁)、summary(一句话结论,单一性=只讲一件事)、"
            "不重复原文、不含立场词。**另外要给这条知识判一个归属库 library**：\n"
            "  library=\"matsci\"   材料科学**基础通用**知识：晶体结构与晶体学、点缺陷/位错/扩散机制、"
            "热力学与相平衡、烧结与合成的一般原理、表征与计算方法本身(XRD/SEM/TEM/DFT)、"
            "金属导电性与合金化的普适规律、氧化与腐蚀的普适机理——**换个材料体系仍然成立**。\n"
            "  library=\"maxphase\" **MAX 相专属**知识：A 位固溶(Ti2AlC/Ti2SnC/Ti2(Al,Sn)C/Ti2(Al,Bi)C 等)、"
            "M-A 键与纳米层状结构、Sn(或金属)晶须的生长与抑制、Cu-Ti2AlC 界面反应、"
            "MAX 相合成路线(熔盐法/燃烧合成)、MAX 相的自愈合/氧化/腐蚀行为——**必须点名具体相或 MAX 相特有现象**。\n"
            "  判别法（务必照做）：把句子里 MAX/Ti2AlC/Ti2SnC/Cr2AlC/晶须 等**具体对象去掉后仍然成立** ⇒ matsci；"
            "去掉后就不成立 ⇒ maxphase。\n"
            "  正例 matsci：「Cu 的导电性优于多数金属，固溶原子散射电子会降低导电率」。\n"
            "  正例 maxphase：「Ti2AlC 的 A 位被 Sn 取代后自愈合温度下降」。\n"
            "  反例（错误做法）：把「位错攀移控制扩散」判成 maxphase；把「Ti2AlC 的晶格常数」判成 matsci；"
            "或者因为文献大多是 MAX 相就一律判 maxphase。\n"
            "返回 JSON。\n证据主张：" + claim + "\n原文摘录：" + ev_text
        )
        system = ('你是知识提炼器：只输出 JSON {"concept":"","summary":"","library":"matsci|maxphase"}，不要解释。')
    else:
        ask = ("从以下证据提炼一条知识。要求：concept(概念名,简洁)、summary(一句话结论,单一性=只讲一件事)、"
               "不重复原文、不含立场词。返回 JSON。\n证据主张：" + claim + "\n原文摘录：" + ev_text)
        system = '你是知识提炼器：只输出 JSON {"concept":"","summary":""}，不要解释。'
    res = llm_chat(ask, system=system)
    if res.get("error"):
        return {"evidence_id": ev["id"], "error": res["error"]}
    obj = extract_json(res.get("content", ""))
    if not isinstance(obj, dict):
        return {"evidence_id": ev["id"], "skipped": "bad json"}
    concept = str(obj.get("concept") or "").strip()
    summary = str(obj.get("summary") or "").strip()
    if not concept or not summary:
        return {"evidence_id": ev["id"], "skipped": "empty fields"}
    # 归属库：强制 > 模型判断（白名单校验）> 兜底
    picked = str(obj.get("library") or "").strip().lower()
    if force_library:
        library, how = force_library, "forced"
    elif picked in KNOWLEDGE_LIBRARIES:
        library, how = picked, "classified"
    else:
        library, how = default_library, "fallback"
    try:
        kn = store.create_knowledge_item({
            "concept": concept, "summary": summary,
            "workspace_id": workspace_id,
            "library": library,  # P21：按条目归属；bias 不在此产生
            "sources": [ev["id"]],
        })
        return {"evidence_id": ev["id"], "knowledge_id": kn["id"],
                "library": library, "library_source": how}
    except (DomainError, sqlite3.IntegrityError) as exc:
        # P21：库名被服务端/触发器拒绝（如旧库白名单未迁移 ⇒ RAISE(ABORT,'invalid library')）时
        # 只记一条可计数的错误，**不让整轮夜间加工崩在中途**（journal 里体现为 knowledge_errors）
        return {"evidence_id": ev["id"], "error": str(exc), "library": library, "library_source": how}


def process_archive_to_knowledge(store, archive_row):
    """单条 deepmemory 原料归档 → LLM 提炼知识。status=raw→processed。"""
    memory_id = archive_row["memory_id"]
    summary = archive_row["summary"] or ""
    sources = archive_row["sources_json"] or "[]"
    try:
        sources = json.loads(sources)
    except Exception:
        sources = []
    src_text = "\n".join(str(s.get("content") or "") for s in sources[:5])
    workspace_id = archive_row["workspace_id"] or ""
    res = llm_chat(
        "从以下记忆原料提炼一条知识。要求：concept(概念名,简洁)、summary(一句话结论,单一性=只讲一件事)、"
        "不重复原文。返回 JSON。\n记忆摘要：" + summary + "\n原始对话摘录：" + (src_text[:1500] or "无"),
        system="你是知识提炼器：只输出 JSON {\"concept\":\"\",\"summary\":\"\"}，不要解释。",
    )
    if res.get("error"):
        return {"memory_id": memory_id, "error": res["error"], "staged": False}
    obj = extract_json(res.get("content", ""))
    if not isinstance(obj, dict):
        return {"memory_id": memory_id, "skipped": "bad json", "staged": False}
    concept = str(obj.get("concept") or "").strip()
    summary_k = str(obj.get("summary") or "").strip()
    if not concept or not summary_k:
        return {"memory_id": memory_id, "skipped": "empty fields", "staged": False}
    try:
        kn = store.create_knowledge_item({
            "concept": concept, "summary": summary_k,
            "workspace_id": workspace_id,
            "library": archive_row.get("library") or "runtime",
            "source_memory_id": memory_id,  # 溯源链：knowledge → memory_archive(memory_id)
        })
        # 标记归档已加工
        with store._connect() as conn:
            conn.execute("UPDATE memory_archive SET status='processed' WHERE memory_id=?", (int(memory_id),))
        return {"memory_id": memory_id, "knowledge_id": kn["id"], "staged": True}
    except DomainError as exc:
        return {"memory_id": memory_id, "error": str(exc), "staged": False}


def process_archive_batch(store, workspace_id="", limit=50):
    """raw 归档 → processed（提炼 knowledge）。返回统计。"""
    with store._connect() as conn:
        sql = "SELECT * FROM memory_archive WHERE status='raw'"
        args = []
        if workspace_id:
            sql += " AND workspace_id=?"
            args.append(workspace_id)
        sql += " ORDER BY id LIMIT ?"
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
    n = 0
    for row in rows:
        r = process_archive_to_knowledge(store, dict(row))
        if r.get("staged"):
            n += 1
        elif r.get("error"):
            print("  archive#%s: %s" % (r.get("memory_id"), r.get("error")), file=sys.stderr)
    return n


def select_documents(store, doc_limit=20, doc_ids=None, force=False):
    """P17 文档级门槛：挑出「本轮该处理的文档」，避免每晚把同一批重抽一遍。

    入队条件：
      * `doc_ids` 指定了 id —— **显式指定即入队，跳过水位线**（`--doc 3` 就该处理 doc#3；
        否则该开关会在"文档已有证据且 updated_at 不新"时**静默什么都不做**——那正是要消灭的病）；
      * 该文档**还没有任何存活证据**（新文档 / 刚补上正文的 PDF 文档）——主判据；
      * `documents.updated_at` **大于**该文档最后一条证据的 `created_at`
        （正文或元数据在出证据之后被改过 ⇒ 值得重抽；自动抽取 hook 补 `full_text`
         时会顶 `updated_at`，所以「附件变更 → 补正文 → 重新入队」自动自洽）；
      * `force=True`（显式全量重抽，等于改造前的行为；与 `doc_ids` 并存时，`doc_ids` 只限定范围）。
    统一仍要求 `lifecycle_status='active'` 且 `full_text != ''`。
    返回 (docs, reasons) —— reasons 为 {doc_id: 'explicit'|'no_evidence'|'updated_after_evidence'|'forced'}。
    """
    sql = ("SELECT d.*,"
           " (SELECT COUNT(*) FROM evidence e WHERE e.doc_id=d.id AND e.deleted_at IS NULL) AS ev_count,"
           " (SELECT COALESCE(MAX(e.created_at),0) FROM evidence e"
           "   WHERE e.doc_id=d.id AND e.deleted_at IS NULL) AS ev_last"
           " FROM documents d"
           " WHERE d.deleted_at IS NULL AND d.lifecycle_status='active' AND d.full_text != ''")
    args = []
    if doc_ids:
        sql += " AND d.id IN (%s)" % ",".join("?" * len(doc_ids))
        args += [int(i) for i in doc_ids]
    if not force and not doc_ids:
        # 水位线只在「默认选档」时生效；给了 doc_ids 就是显式指定，跳过门槛
        sql += (" AND (NOT EXISTS (SELECT 1 FROM evidence e WHERE e.doc_id=d.id AND e.deleted_at IS NULL)"
                " OR d.updated_at > COALESCE((SELECT MAX(e.created_at) FROM evidence e"
                "   WHERE e.doc_id=d.id AND e.deleted_at IS NULL), 0))")
    sql += " ORDER BY d.id DESC LIMIT ?"
    args.append(int(doc_limit))
    with store._connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    docs, reasons = [], {}
    for row in rows:
        d = dict(row)
        n_ev, last_ev = d.pop("ev_count", 0), d.pop("ev_last", 0)
        if force:
            why = "forced"
        elif doc_ids:
            why = "explicit"
        elif not n_ev:
            why = "no_evidence"
        else:
            why = "updated_after_evidence"
        reasons[d["id"]] = why
        docs.append(d)
    return docs, reasons


def run_once(store=None, doc_limit=20, dry_run=False, doc_ids=None, force=False,
             default_library="runtime", force_library=""):
    """一次夜间加工：文献 → 证据 → 知识。返回统计。

    P17：选档默认带**文档级门槛**（只处理没证据 / 出证据后被改过的文档），
    重复跑第 2 次不会再把同一批重抽一遍。要看/改选档用 --doc <id> 或 --force。

    P21 知识归属库三档（优先级从高到低）：
      1. `force_library` 非空 ⇒ **强制**全部条目进该库（跳过 LLM 判断）；
      2. LLM 逐条判出的 `library` 且在白名单内 ⇒ 用它（`library_counts` 记账）；
      3. 判不出/值不认识 ⇒ 用 `default_library`（CLI `--library`，**缺省 runtime** ⇒ 老路径行为不变）。
    """
    store = store or LiteratumStore(DB_PATH)
    docs, reasons = select_documents(store, doc_limit=doc_limit, doc_ids=doc_ids, force=force)
    if doc_ids:
        # 显式点了名却没入队 ⇒ 必须吭声（否则又是一个"静默无效"的开关）
        missing = [i for i in doc_ids if i not in reasons]
        if missing:
            print("[nightly] 注意：--doc 指定的这些 id 未入队（不存在 / 已软删 / 非 active /"
                  " full_text 为空，或被 --limit 截断）：%s" % missing, file=sys.stderr)
    out = {"documents": len(docs), "evidence_added": 0, "knowledge_added": 0, "per_doc": [],
           "stance_conflict_count": 0, "library_counts": {},
           "default_library": default_library, "force_library": force_library or "",
           "selection": [{"doc_id": d["id"], "reason": reasons.get(d["id"], "")} for d in docs]}
    if dry_run:
        return out
    for doc in docs:
        r = process_document(store, doc)
        out["per_doc"].append(r)
        out["evidence_added"] += r.get("evidence_added", 0)
        # P9：本夜有多少条证据是「同文本、与库中既有行立场相反」→ 独立落行，journal 可见
        out["stance_conflict_count"] += r.get("stance_conflict_count", 0)
    # 证据 → 知识
    with store._connect() as conn:
        evs = conn.execute(
            "SELECT * FROM evidence WHERE deleted_at IS NULL AND doc_id IS NOT NULL"
            " AND id NOT IN (SELECT evidence_id FROM evidence_source) ORDER BY id LIMIT ?",
            (doc_limit * 5,),
        ).fetchall()
    library_counts = {}   # P21：按条目归属计数（journal 对账用）
    for ev in evs:
        r = process_evidence_to_knowledge(store, dict(ev), default_library=default_library,
                                          force_library=force_library)
        lib = r.get("library")
        if lib and r.get("knowledge_id"):
            # P21：按条目归属计数进 journal（对账用；分类失败时这里会全是兜底库）
            library_counts[lib] = library_counts.get(lib, 0) + 1
        if r.get("knowledge_id"):
            out["knowledge_added"] += 1
        elif r.get("error"):
            out["knowledge_errors"] = out.get("knowledge_errors", 0) + 1
    out["library_counts"] = library_counts
    # 归档层加工：memory_archive raw → knowledge（v0.3 专属对接主通道）
    # 不传全局 workspace_id：每条归档按其自身 workspace_id 加工（process_archive_to_knowledge 读 archive_row）。
    # 历史 bug：此处曾硬编码 "deepseek-harness"（假工作区），导致过滤不到真实归档、夜间空转。
    arch_added = process_archive_batch(store, limit=doc_limit)
    out["archive_processed"] = arch_added
    out["knowledge_added"] += arch_added
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="literature 夜间加工管线")
    ap.add_argument("--dry-run", action="store_true", help="只统计不加工（其余统计口径相同）")
    ap.add_argument("--limit", type=int, default=20)
    # P17 覆盖开关：默认走文档级门槛；要重抽指定/全部文档时显式给这两个参数
    ap.add_argument("--doc", action="append", type=int, default=[],
                    help="只处理指定文档 id（可重复；绕过门槛，仍要求 full_text 非空）")
    ap.add_argument("--force", action="store_true",
                    help="忽略文档级门槛，对所有有正文的活跃文档重抽（改造前的行为）")
    # P21 知识归属库：--library 是**兜底**（判不出/判错时用），--force-library 是**强制**（跳过判断）
    ap.add_argument("--library", default="runtime", choices=list(KNOWLEDGE_LIBRARIES),
                    help="知识归属**兜底**库（LLM 判不出/值不认识时用；缺省 runtime = 老行为）")
    ap.add_argument("--force-library", default="", choices=[""] + list(KNOWLEDGE_LIBRARIES),
                    help="**强制**全部条目进该库（覆盖 LLM 逐条判断；缺省空 = 按条目分类）")
    args = ap.parse_args()
    result = run_once(doc_limit=args.limit, dry_run=args.dry_run,
                      doc_ids=args.doc or None, force=args.force,
                      default_library=args.library, force_library=args.force_library)
    print(json.dumps(result, ensure_ascii=False, indent=2))
