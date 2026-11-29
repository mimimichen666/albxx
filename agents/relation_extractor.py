# -*- coding: utf-8 -*-
"""
relation_extractor.py —— P1-1阶段2: 语义关系抽取（谁站在谁肩膀上，谁在推翻谁）
================================================================
只对有引用关系的论文对做LLM判定（引用边天然预筛，避免O(n²)全量配对），
读双方摘要输出: 继承/改进/对比/互补 + 置信度 + 理由。

设计约束（对应工作计划P1-1阶段2）:
  1. 配对量=引用边数（典型40-80对），每对只读摘要（便宜快速）
  2. 判定结果写cache（pair键），重跑同主题零LLM消费
  3. 置信度<0.6 的边标 pending（"待核验"，前端虚线灰，不硬下结论）
  4. 矛盾⚡边直接从 conflicts.json 并入（复用conflict_detector，零新调用）
  5. 失败率>30% 或无引用边 → 降级为仅引用骨架（阶段1时间轴保底）

产物: data/relations.json
  {
    topic, generated_at, degraded: bool,     # degraded=true=仅引用骨架
    stats: {pairs, judged, failed, pending, conflict_merged},
    nodes: [{id, title, year, cited_by, cid, ext}],     # ext=true=外部奠基经典
    edges: [{src, dst, kind, relation, confidence,
             explanation, pending}],                    # src=晚(引用方) dst=早(被引方)
  }
  kind: "citation"（纯引用骨架边, 无语义判定或判定失败）| "semantic" | "conflict"

2026-11-29扩展（用户拍板）: 节点来源从milestones升级为timeline.graph_nodes
（全部检索集论文 ∪ 外部奠基经典）——只要双方摘要可得（外部经典摘要
来自OpenAlex倒排索引重组），retrieved→external 对同样做LLM语义判定；
摘要缺失的外部经典退化为纯引用边（前因后果遍历仍可用）。
"""

import datetime
import json
import os
import sys

from pydantic import BaseModel, Field

# 直接运行本文件自检时，把项目根目录加入path（被import时不需要）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config

RELATIONS_PATH = os.path.join(config.DATA_DIR, "relations.json")
FAILURE_DEGRADE = 0.30   # LLM判定失败率超过30% → 降级仅引用骨架
PENDING_CONF = 0.60      # 置信度低于此值 → 标"待核验"

# 语义关系取值与前端配色（relation → CSS颜色由前端映射）
RELATIONS = ("继承", "改进", "对比", "互补")


class _Judge(BaseModel):
    relation: str = Field(description="四选一: 继承/改进/对比/互补")
    confidence: float = Field(description="0-1置信度")
    explanation: str = Field(description="50字以内判定理由，必须基于摘要内容")


def _cache_get(key):
    try:
        import cache as _cache
        return _cache.get(f"relation:{key}")
    except Exception:
        return None


def _cache_put(key, val):
    try:
        import cache as _cache
        _cache.put(f"relation:{key}", {"judgment": val})
    except Exception:
        pass


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _judge_pair(src, dst):
    """单对LLM判定。src/dst为节点信息dict（title/abstract字段）。
    src=引用方(晚), dst=被引方(早)。返回dict或None。"""
    import llm_client

    a = (src.get("abstract") or "").strip()[:400]
    b = (dst.get("abstract") or "").strip()[:400]
    if not a or not b:
        return None  # 摘要缺失不判定（避免LLM凭标题脑补）
    prompt = f"""论文A（较新，引用了论文B）: 《{src.get('title')}》
摘要A: {a}

论文B（较早，被A引用）: 《{dst.get('title')}》
摘要B: {b}

请判定A对B的语义关系，四选一:
- 继承: A直接沿用B的方法/框架/理论作为基础
- 改进: A在B的基础上做了明确改进/扩展/性能提升
- 对比: A把B作为baseline进行实验对比
- 互补: A与B研究同一问题的不同侧面，结论可互为补充
若摘要不足以判断任何一类，给置信度<0.3。
只输出JSON对象: {{"relation": "继承", "confidence": 0.8, "explanation": "..."}}"""
    plan = llm_client.chat_json(
        [{"role": "system",
          "content": "你是论文关系分析专家，只输出合法JSON，"
                     "判定必须基于两篇摘要的实际内容。"},
         {"role": "user", "content": prompt}],
        schema_class=_Judge, temperature=0.2)
    rel = plan.relation.strip()
    if rel not in RELATIONS:
        return None
    return {"relation": rel,
            "confidence": max(0.0, min(1.0, float(plan.confidence))),
            "explanation": plan.explanation.strip()[:80]}


def build(topic: str, tl=None, conflicts=None, save_path=None) -> dict:
    """抽取语义关系并落盘 data/relations.json。依赖 timeline 的引用边。

    tl/conflicts: 传入已加载的数据（按任务快照重建历史任务时用快照
                  内容），缺省读共享 data/timeline.json / conflicts.json
    save_path: 落盘路径（默认共享 data/relations.json）
    """
    if tl is None:
        tl = _load_json(os.path.join(config.DATA_DIR, "timeline.json"))
    # 注意: 边为空也要构建节点（孤立节点+遍历面板仍然可用），
    # 只有timeline整个缺失才算"无数据"
    if not tl:
        data = {"topic": topic,
                "generated_at": datetime.datetime.now().isoformat(
                    timespec="seconds"),
                "degraded": True,
                "stats": {"pairs": 0, "judged": 0, "failed": 0,
                          "pending": 0, "conflict_merged": 0},
                "nodes": [], "edges": []}
        _save(data)
        return data

    # 节点 = timeline.graph_nodes（全部检索集论文 ∪ 外部奠基经典，ext=true）
    # 兼容旧数据: graph_nodes缺失时退回milestones
    src_nodes = tl.get("graph_nodes") or tl.get("milestones") or []
    nodes = [{"id": n["id"], "title": n["title"], "year": n.get("year"),
              "cited_by": n.get("cited_by", 0), "cid": n.get("cid", ""),
              "ext": bool(n.get("ext"))}
             for n in src_nodes]
    node_ids = {n["id"] for n in nodes}
    # 判定材料直接用timeline节点的摘要（graph_nodes带ABSTRACT_TRIM截断后的
    # 摘要，与_judge_pair的400字符上限对齐），不再依赖papers_meta——
    # 外部经典不在papers_meta里，这样retrieved→external对也能判定
    info = {n["id"]: n for n in src_nodes}

    edges, failed, judged, pending = [], 0, 0, 0
    for e in tl["edges"]:
        src, dst = e["src"], e["dst"]
        if src not in node_ids or dst not in node_ids:
            continue  # 两端不都是节点（理论不该发生）→丢弃，防前端幽灵节点
        if not (info[src].get("abstract") or "").strip() \
                or not (info[dst].get("abstract") or "").strip():
            edges.append({"src": src, "dst": dst, "kind": "citation",
                          "relation": "", "confidence": 0,
                          "explanation": "", "pending": False})
            continue
        key = f"{src}->{dst}"
        cached = _cache_get(key)
        j = cached.get("judgment") if cached else None
        if not j:
            try:
                j = _judge_pair(info[src], info[dst])
                if j:
                    _cache_put(key, j)
            except Exception:
                j = None
        if not j:
            failed += 1
            edges.append({"src": src, "dst": dst, "kind": "citation",
                          "relation": "", "confidence": 0,
                          "explanation": "", "pending": False})
            continue
        judged += 1
        is_pending = j["confidence"] < PENDING_CONF
        if is_pending:
            pending += 1
        edges.append({"src": src, "dst": dst, "kind": "semantic",
                      "relation": j["relation"],
                      "confidence": round(j["confidence"], 2),
                      "explanation": j["explanation"],
                      "pending": is_pending})

    # 矛盾⚡边并入（conflict_detector产物，零新LLM调用）
    if conflicts is None:
        conflicts = _load_json(os.path.join(
            config.DATA_DIR, "conflicts.json")) or []
    conflict_merged = 0
    for c in conflicts or []:
        a_id, b_id = c.get("paper_a_id", ""), c.get("paper_b_id", "")
        if a_id in node_ids and b_id in node_ids and a_id != b_id:
            edges.append({"src": a_id, "dst": b_id, "kind": "conflict",
                          "relation": "矛盾", "confidence": 0.9,
                          "explanation": (c.get("explanation") or "")[:80],
                          "pending": False})
            conflict_merged += 1

    # 降级开关: 无引用边可判定 或 失败率超阈值 → 全部退化为引用骨架
    # failed分母是"有摘要可判定"的边数（纯引用边不计入失败率）
    judged_total = sum(1 for e in tl["edges"]
                       if e["src"] in node_ids and e["dst"] in node_ids
                       and (info[e["src"]].get("abstract") or "").strip()
                       and (info[e["dst"]].get("abstract") or "").strip())
    degraded = judged_total == 0 or failed / max(judged_total, 1) > FAILURE_DEGRADE
    if degraded:
        for e in edges:
            if e["kind"] != "conflict":
                e["kind"], e["relation"], e["pending"] = "citation", "", False

    data = {"topic": topic,
            "generated_at": datetime.datetime.now().isoformat(
                timespec="seconds"),
            "degraded": degraded,
            "stats": {"pairs": judged_total, "judged": judged,
                      "failed": failed, "pending": pending,
                      "conflict_merged": conflict_merged},
            "nodes": nodes, "edges": edges}
    os.makedirs(config.DATA_DIR, exist_ok=True)
    path = save_path or RELATIONS_PATH
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _save(data):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    tmp = RELATIONS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, RELATIONS_PATH)


def run(topic: str) -> dict:
    """流水线入口（pipeline_worker调用，时间轴阶段之后执行）"""
    return build(topic)


if __name__ == "__main__":
    import sys
    t = sys.argv[1] if len(sys.argv) > 1 else "测试主题"
    d = build(t)
    s = d["stats"]
    print(f"降级={d['degraded']} 引用对{s['pairs']} 判定{s['judged']} "
          f"失败{s['failed']} 待核验{s['pending']} 并入矛盾{s['conflict_merged']} "
          f"→ {RELATIONS_PATH}")
