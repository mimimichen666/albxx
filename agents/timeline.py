# -*- coding: utf-8 -*-
"""
timeline.py —— P1-1阶段1: 研究时间轴（里程碑+编年史）
================================================================
回答"领域怎么走到今天"：把本次检索到的论文按年份铺开成时间轴，
每年选里程碑节点，LLM自适应划分时代段并为每段生成编年史叙事。

设计约束（对应工作计划P1-1阶段1验收标准）:
  1. 零新检索——复用 papers_meta.json + synthesizer 的引用双通道
     （OpenAlex referenced_works 主路径, 全走cache, 不花钱）
  2. 编年史严格基于给定材料: 每句提及论文必须带[C编号]，
     prompt 明令禁止编造未提供的文献/数据/结论
  3. 时代段划分由LLM按论文年份分布自适应决定（用户拍板方案），
     LLM失败时降级为等分年份区间，时间轴结构永不缺席
  4. 里程碑评分 = log1p(被引) + 2×图内入度（被后来论文引用=奠基性）
  5. 节点不只检索集内（用户2026-11-29拍板）: 检索集论文引用的外部
     奠基经典也拉元数据、按同款评分入选里程碑，时间轴与图谱以
     "所有重要论文"为节点做前因后果遍历。外部论文只取被引方向
     一层（检索集→经典），不递归爬全学术史

产物: data/timeline.json
  {
    topic, generated_at,
    eras: [{start, end, label, chronicle}],        # 编年史段落
    milestones: [{cid, id, title, year, cited_by, in_degree,
                  abstract, ext}],                 # ext=true=外部经典
    graph_nodes: [{...同milestones但含全部检索集论文}],  # 图谱节点集
    edges: [{src, dst}],                            # 引用边(citing→cited, 含外部经典)
    year_min, year_max,
    stats: {papers, ext_important, ext_candidates}
  }

前端: static/index.html「🕐 时间轴」一级标签消费（年份滑块+里程碑卡+编年史面板）
"""

import datetime
import json
import math
import os
import sys

from pydantic import BaseModel, Field

# 直接运行本文件自检时，把项目根目录加入path（被import时不需要）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config

TIMELINE_PATH = os.path.join(config.DATA_DIR, "timeline.json")

# 每年最多选几个里程碑（防止大年份刷屏）
PER_YEAR_CAP = 2
# 外部奠基经典纳入上限（防止一篇综述的几十条引用把时间轴淹掉）
EXT_CAP = 30
# 编年史只给LLM看摘要前N字符（控制token，叙事够用即可）
ABSTRACT_TRIM = 400


def _load_papers():
    """读papers_meta.json → PaperMeta对象列表（复用models结构）"""
    from models import PaperMeta
    path = os.path.join(config.DATA_DIR, "papers_meta.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []
    out = []
    for d in raw or []:
        try:
            out.append(PaperMeta(**d))
        except Exception:
            continue
    return out


def _norm_wid(x):
    """OpenAlex返回的引用ID可能是完整URL（https://openalex.org/W123），
    统一归一成W短ID——否则与papers_meta里的openalex_id对不上，
    同一篇论文会分裂成"内部节点+外部经典"两个分身"""
    x = (x or "").strip()
    return x.rsplit("/", 1)[-1] if x else x


def _collect_edges(papers):
    """引用边收集（内部互引 + 外部被引经典统计）。

    复用 synthesizer._fetch_references 双通道（OpenAlex主路径, cache命中
    秒回——综合阶段刚拉过一遍, 这里基本零网络开销）。单篇失败置空不影响整体。

    返回 (edges, ext_citing):
      edges: 检索集内部互引边（citing→cited, dst归一到arxiv主键）
      ext_citing: 外部W-ID → 引用它的检索集论文arxiv_id列表
                  （"被我们的论文站在肩膀上"=奠基性信号, 与图内入度同构）
    """
    from concurrent.futures import ThreadPoolExecutor

    from agents import synthesizer as _syn

    our_ids = {p.arxiv_id for p in papers}
    our_ids |= {p.openalex_id for p in papers if getattr(p, "openalex_id", "")}
    # W-ID → arXiv主键归一（与build_graph同款，防分身节点）
    wid_to_arxiv = {p.openalex_id: p.arxiv_id
                    for p in papers if getattr(p, "openalex_id", "")}

    edges, ext_citing = [], {}
    with ThreadPoolExecutor(max_workers=8) as executor:
        def _safe(_p):
            try:
                return _p, _syn._fetch_references(_p)
            except Exception:
                return _p, []

        for p, refs in executor.map(_safe, papers):
            seen = set()
            for ref in refs or []:
                ref = _norm_wid(ref)
                ref = wid_to_arxiv.get(ref, ref)
                if ref == p.arxiv_id or ref in seen:
                    continue
                seen.add(ref)
                if ref in our_ids:
                    edges.append({"src": p.arxiv_id, "dst": ref})
                else:
                    ext_citing.setdefault(ref, []).append(p.arxiv_id)
    return edges, ext_citing


def _fetch_ext_meta(ext_ids):
    """批量拉取外部被引经典的元数据（title/year/cited_by/abstract）。

    2026-11-29重构（单作品循环→批量端点）: 旧实现8线程逐篇调
    _oa_get_work单作品端点，上百个引用ID瞬间打爆OpenAlex突发限流
    （429风暴熔断），"操作系统"任务在限流期跑出ext_candidates=0、
    外部经典整体消失——用户报障的直接根因。改用 /works 集合端点的
    filter=openalex_id:W1|W2|... 批量查询，150篇/请求，请求量降两个
    数量级，且走 _oa_request 缓存层（同主题重跑零网络消耗）。

    OpenAlex对老论文常缺摘要，缺了不影响上时间轴，只是语义判定
    拿不到（relation_extractor兜底纯引用边）。
    """
    from agents import searcher as _searcher

    ids = [w for w in (_norm_wid(x) for x in ext_ids)
           if w.startswith("W")]
    out = {}
    BATCH = 50  # OpenAlex的OR过滤上限50个值（150会400 Bad Request）
    for i in range(0, len(ids), BATCH):
        chunk = ids[i:i + BATCH]
        data = _searcher._oa_request({
            "filter": "openalex_id:" + "|".join(chunk),
            "per_page": len(chunk),
            "select": "id,title,publication_year,cited_by_count,"
                      "abstract_inverted_index",
        })
        for w in (data or {}).get("results", []):
            wid = _norm_wid(w.get("id") or "")
            if not wid.startswith("W"):
                continue
            title = (w.get("title") or "").strip()
            if not title:
                continue
            abstract = _searcher._oa_abstract_to_text(
                w.get("abstract_inverted_index")) or ""
            out[wid] = {"title": title,
                        "year": w.get("publication_year"),
                        "cited_by": w.get("cited_by_count") or 0,
                        "abstract": abstract.strip()[:ABSTRACT_TRIM]}
    return out


def _entry(nid, title, year, cited_by, in_degree, abstract, ext):
    """统一节点条目结构（milestones 与 graph_nodes 共用）"""
    return {"id": nid, "title": title,
            "year": year if isinstance(year, int) else None,
            "cited_by": cited_by if isinstance(cited_by, int) and cited_by >= 0 else 0,
            "in_degree": in_degree,
            "abstract": (abstract or "").strip()[:ABSTRACT_TRIM],
            "ext": ext}


def _pick_milestones(papers, edges, ext_meta, ext_citing):
    """按年份分组选里程碑: 评分 = log1p(被引) + 2×图内入度。

    候选 = 检索集论文 ∪ 外部被引经典（ext_meta）。in_degree 对内部
    论文是检索集内引用它的篇数；对外部经典是检索集内有多少篇引用它——
    同一含义："被后来的论文站在肩膀上"。
    """
    in_deg = {}
    for e in edges:
        in_deg[e["dst"]] = in_deg.get(e["dst"], 0) + 1

    cands = [_entry(p.arxiv_id, p.title, p.year, p.cited_by,
                    in_deg.get(p.arxiv_id, 0), p.abstract, False)
             for p in papers]
    cands += [_entry(wid, meta["title"], meta["year"], meta["cited_by"],
                     len(ext_citing.get(wid) or []), meta["abstract"], True)
              for wid, meta in ext_meta.items()]

    by_year = {}
    for c in cands:
        y = c["year"]
        if y is None or y <= 1900 or y > datetime.date.today().year + 1:
            continue  # 年份缺失/异常的论文不上时间轴（前端按年铺开需要年份）
        by_year.setdefault(y, []).append(c)

    milestones = []
    for y, cs in sorted(by_year.items()):
        scored = [(math.log1p(c["cited_by"]) + 2 * c["in_degree"], c)
                  for c in cs]
        scored.sort(key=lambda t: -t[0])
        # 每年cap个名额 + 检索集论文保底入选——外部经典被引数天然碾压
        # 内部论文（Adam/GAN等10万+被引经典会占满同年名额，把检索集
        # 核心论文挤掉），但检索集本身是用户要综述的对象，必须全部出现
        picked = scored[:PER_YEAR_CAP]
        picked += [(s, c) for s, c in scored[PER_YEAR_CAP:] if not c["ext"]]
        for _, c in picked:
            milestones.append(dict(c))
    # 时间从早到晚排，C编号按时间序分配（编年史阅读顺序）
    milestones.sort(key=lambda m: (m["year"], m["title"]))
    for i, m in enumerate(milestones, 1):
        m["cid"] = f"C{i}"
    return milestones


def _segment_eras_llm(milestones, topic):
    """LLM自适应时代段划分（用户拍板方案）：按年份分布与研究脉络分段。

    返回 [{start, end, label}]；LLM失败返回 []（调用方降级等分）。
    """
    import llm_client

    lines = [f"研究主题: {topic}", "",
             "里程碑论文清单（年份升序，C编号为引用标识）:"]
    for m in milestones:
        lines.append(f"[{m['cid']}] {m['year']}年 《{m['title']}》 "
                     f"被引{m['cited_by']}")
    prompt = "\n".join(lines) + """

请把上述年份范围划分为2-5个连续的时代段（研究发展阶段）。
要求:
1. 段与段首尾相接、不重叠，完整覆盖最早年到最晚年
2. 分段边界由论文密度和研究脉络决定（如某年前后论文数量突变、
   方法范式转换的时间点），不是机械等分
3. 每段起一个简短中文标签（8字以内），概括该阶段的研究特征
只输出JSON对象（不要输出裸数组）:
{"eras": [{"start": 2015, "end": 2018, "label": "奠基期"}, ...]}"""
    try:
        plan = llm_client.chat_json(
            [{"role": "system",
              "content": "你是学术史分析专家，只输出合法JSON。"},
             {"role": "user", "content": prompt}],
            schema_class=EraPlan, temperature=0.2)
        out = []
        for e in plan.eras:
            if isinstance(e.start, int) and isinstance(e.end, int):
                out.append({"start": e.start, "end": e.end,
                            "label": (e.label or "").strip()[:12]})
        return out
    except Exception:
        return []


class _Era(BaseModel):
    start: int
    end: int
    label: str = ""


class EraPlan(BaseModel):
    """chat_json 的分段schema（本模块局部定义，不进models.py）"""

    eras: list[_Era] = Field(default_factory=list)


def _segment_eras_fallback(milestones):
    """降级分段: 按年份等分3段（时间轴结构永不缺席的保底）"""
    ys = [m["year"] for m in milestones]
    lo, hi = min(ys), max(ys)
    if hi == lo:
        return [{"start": lo, "end": hi, "label": "研究集中期"}]
    span = (hi - lo + 1) / 3
    names = ["早期探索", "快速发展", "近期进展"]
    out = []
    for i in range(3):
        s = lo + int(i * span)
        e = lo + int((i + 1) * span) - 1 if i < 2 else hi
        if i == 0:
            s = lo
        out.append({"start": s, "end": e, "label": names[i]})
    return out


def _chronicle_llm(era, milestones_in, topic):
    """单时代段编年史叙事。硬约束: 只用给定材料、提及必带[C编号]。"""
    import llm_client

    lines = [f"研究主题: {topic}",
             f"时代段: {era['start']}-{era['end']}年 ({era['label']})", "",
             "该时段的里程碑论文:"]
    for m in milestones_in:
        lines.append(f"[{m['cid']}] {m['year']}年 《{m['title']}》")
        if m["abstract"]:
            lines.append(f"    摘要: {m['abstract']}")
    prompt = "\n".join(lines) + """

请为这个时代段写一段150-250字的编年史叙事，要求:
1. 严格基于上述材料，禁止编造未提供的文献、数据、结论或人物
2. 提及任何一篇论文必须用其[C编号]标注，如"梯度裁剪由[C2]奠定"
3. 叙述脉络: 该阶段要解决什么问题 → 代表工作做了什么 → 留下什么伏笔
4. 只输出正文段落，不要标题、不要列表"""
    try:
        return llm_client.chat(
            [{"role": "system",
              "content": "你是严谨的学术史撰稿人，忠于给定材料，"
                         "绝不编造文献或数据。"},
             {"role": "user", "content": prompt}],
            temperature=0.3).strip()
    except Exception:
        return ""


def build(topic: str, papers=None, save_path=None) -> dict:
    """构建时间轴数据并落盘，返回数据dict。

    papers: 指定论文列表（默认读共享 data/papers_meta.json）——
            按任务快照重建历史任务时传快照meta.json里的论文
    save_path: 落盘路径（默认共享 data/timeline.json）
    """
    if papers is None:
        papers = _load_papers()
    if not papers:
        raise RuntimeError("papers_meta.json为空，先运行流水线")

    edges, ext_citing = _collect_edges(papers)
    # 外部奠基经典: 按被检索集引用的论文数预筛（没人引用的外部ID不拉），
    # 拉到元数据后再按同款评分取top-N，防止一篇综述的引用清单淹掉时间轴
    ext_cand_ids = [wid for wid, srcs in ext_citing.items() if srcs]
    ext_meta = _fetch_ext_meta(ext_cand_ids)
    scored_ext = sorted(
        ext_meta.items(),
        key=lambda kv: -(math.log1p(kv[1]["cited_by"])
                         + 2 * len(ext_citing.get(kv[0]) or [])))
    ext_selected = {wid for wid, _ in scored_ext[:EXT_CAP]}

    # 上限过滤: 只让top-N经典参与里程碑评选（防止泛滥淹掉时间轴）
    ext_meta_sel = {wid: m for wid, m in ext_meta.items()
                    if wid in ext_selected}
    milestones = _pick_milestones(papers, edges, ext_meta_sel, ext_citing)
    if not milestones:
        raise RuntimeError("无带有效年份的论文，无法构建时间轴")

    # 图谱节点集 = 全部检索集论文 ∪ 入选外部经典（milestones只是
    # 时间轴卡片子集；图谱要能遍历到每篇检索论文的前因后果）
    sel_ext_mids = {m["id"] for m in milestones if m.get("ext")}
    graph_nodes = [_entry(p.arxiv_id, p.title, p.year, p.cited_by, 0,
                          p.abstract, False) for p in papers]
    for wid, meta in ext_meta.items():
        if wid in sel_ext_mids:
            graph_nodes.append(_entry(wid, meta["title"], meta["year"],
                                      meta["cited_by"],
                                      len(ext_citing.get(wid) or []),
                                      meta["abstract"], True))
    in_deg = {}
    for e in edges:
        in_deg[e["dst"]] = in_deg.get(e["dst"], 0) + 1
    # cid 回填（必须在节点集拼装完成后）: 图谱节点标签要显示 C 编号
    # （与时间轴里程碑一一对应）——检索集论文保底入选 milestones、
    # 外部经典入选即 milestones，均能查到
    mid_to_cid = {m["id"]: m["cid"] for m in milestones}
    for n in graph_nodes:
        n["in_degree"] = in_deg.get(n["id"], 0)
        n["cid"] = mid_to_cid.get(n["id"], "")

    # 引用边 = 内部互引 + 检索集→入选外部经典（两端必须都是节点，防幽灵节点）
    all_edges = list(edges)
    for wid in sel_ext_mids:
        for src in ext_citing.get(wid) or []:
            all_edges.append({"src": src, "dst": wid})

    # 时代段: LLM自适应 → 失败降级等分
    eras = _segment_eras_llm(milestones, topic)
    if not eras:
        eras = _segment_eras_fallback(milestones)
    # 编年史: 每段一次LLM调用；段内无里程碑则给占位说明
    for era in eras:
        ms_in = [m for m in milestones
                 if era["start"] <= m["year"] <= era["end"]]
        if ms_in:
            era["chronicle"] = _chronicle_llm(era, ms_in, topic)
        else:
            era["chronicle"] = ""
        era["milestones"] = [m["cid"] for m in ms_in]

    years = [m["year"] for m in milestones if isinstance(m["year"], int)]
    data = {
        "topic": topic,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "eras": eras,
        "milestones": milestones,
        "graph_nodes": graph_nodes,
        "edges": all_edges,
        "year_min": min(years),
        "year_max": max(years),
        "stats": {"papers": len(papers),
                  "ext_important": len(sel_ext_mids),
                  "ext_candidates": len(ext_meta)},
    }
    os.makedirs(config.DATA_DIR, exist_ok=True)
    path = save_path or TIMELINE_PATH
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)  # 原子写，防半截文件
    return data


def rebuild_task(tid: str) -> dict:
    """按任务快照重建 timeline.json + relations.json（历史任务补外部经典）。

    不重跑流水线: 论文清单读快照meta.json、矛盾读快照conflicts.json，
    产物直接写回快照目录——服务端历史任务读快照，前端立即可见。
    用于时间轴/图谱功能升级后给旧任务补数据（如"神经网络""操作系统"
    任务是在外部经典功能上线前/限流期跑的）。
    """
    task_dir = os.path.join(config.DATA_DIR, "tasks", tid)
    meta_path = os.path.join(task_dir, "meta.json")
    if not os.path.exists(meta_path):
        raise RuntimeError(f"任务{tid}快照缺meta.json: {meta_path}")
    with open(meta_path, encoding="utf-8") as f:
        raw = json.load(f)
    from models import PaperMeta
    papers = []
    for d in raw or []:
        try:
            papers.append(PaperMeta(**d))
        except Exception:
            continue

    # 主题从tasks.json取（快照里没有独立topic字段）
    topic = tid
    tasks_json = os.path.join(config.DATA_DIR, "tasks.json")
    if os.path.exists(tasks_json):
        try:
            with open(tasks_json, encoding="utf-8") as f:
                for t in json.load(f) or []:
                    if t.get("id") == tid:
                        topic = t.get("topic") or tid
                        break
        except Exception:
            pass

    data = build(topic, papers=papers,
                 save_path=os.path.join(task_dir, "timeline.json"))

    # 语义关系: 复用刚写好的任务快照timeline + 任务自己的矛盾快照
    def _read(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None

    from agents import relation_extractor as _rel
    _rel.build(topic,
               tl=_read(os.path.join(task_dir, "timeline.json")),
               conflicts=_read(os.path.join(task_dir, "conflicts.json")),
               save_path=os.path.join(task_dir, "relations.json"))
    return data


def run(topic: str) -> dict:
    """流水线入口（pipeline_worker调用）"""
    return build(topic)


if __name__ == "__main__":
    import sys
    argv = sys.argv[1:]
    if argv and argv[0] == "--task":
        # 按任务快照重建历史任务的 timeline+relations（补外部经典）
        d = rebuild_task(argv[1])
        ms = d["milestones"]
        print(f"任务{argv[1]}重建完成: 里程碑{len(ms)}个"
              f"（外部经典{sum(1 for m in ms if m.get('ext'))}个） "
              f"边{len(d['edges'])}条 时代段{len(d['eras'])}个")
    else:
        t = argv[0] if argv else "测试主题"
        d = build(t)
        st = d.get("stats", {})
        print(f"里程碑{len(d['milestones'])}个（含外部经典"
              f"{sum(1 for m in d['milestones'] if m.get('ext'))}个） / "
              f"图谱节点{len(d.get('graph_nodes') or [])}个 / "
              f"引用边{len(d['edges'])}条 / 时代段{len(d['eras'])}个 → {TIMELINE_PATH}")
        print(f"  stats: {st}")
        for e in d["eras"]:
            print(f"  {e['start']}-{e['end']} [{e['label']}] "
                  f"编年史{len(e['chronicle'])}字")
