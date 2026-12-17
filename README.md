---
title: Literature Survey Agent
emoji: 📚
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# 科研文献整理 Agent

基于**多 Agent 协作架构**的文献综述自动生成系统：输入一个研究主题，自动完成
"规划 → 检索 → 提取 → 审查 → 综合 → 知识图谱"全流程，产出**带防幻觉核验**的
综述报告、证据链可穿透到 PDF 原文页面的信息卡片、以及交互式引用图谱 /
研究时间轴 / 语义关系图谱。

> 课程项目：组装现有模型（LLM API）成智能体，**不训练任何新模型**。
> 代码规模：28 个 Python 模块 + 单页前端（约3250行），合计约 **16000 行**。

---

## 一、项目背景与要解决的问题

用 LLM 直接"写综述"存在三类系统性幻觉，且各需要不同的检测手段：

| 幻觉类型 | 典型表现 | 本项目的对策 |
|---|---|---|
| **伪造引用** | 引用了原文里根本不存在的话 | 程序逐字对齐（100%可靠，零成本） |
| **数字篡改** | 原文 95.2% 写成 97.2% / 凭空编造 12% 提升 | 数值程序校验 + LLM 逐词比对 |
| **夸大概括** | "在X数据集上" 写成 "在多个数据集上"、提出→证明 | LLM 原子事实拆分核验 |

另一个问题是**检索盲区**：奠基论文（如 SpikeProp 1999）的摘要不含现代术语，
关键词检索永远召不回——本项目用引用链挖掘+雪球扩展+LLM领域先验解决。

此外，综述写作还缺"讲了什么没讲什么"的自检（盲区报告）、以及把论文之间的
继承/改进/矛盾关系讲清楚的（知识图谱）——这些都被纳入流水线。

## 二、系统分层架构

```
┌────────────────────────────────────────────────────┐
│ 前端层  static/index.html（单页应用，约3250行）      │
│   14个功能标签页 · 分段展示 · 星图交互 · 证据穿透弹窗 │
│   侧栏可收起(结果全屏) · 里程碑一键跳PDF原文核对     │
├────────────────────────────────────────────────────┤
│ 服务编排层  server.py + pipeline_worker.py          │
│   FastAPI 27个端点 · 任务注册表/快照 · SSE实时进度   │
│   流水线子进程（阶段编排/并行调度/预算/取消）         │
├────────────────────────────────────────────────────┤
│ Agent层  agents/（13个Agent，每个对应流水线一阶段）  │
│   规划→检索→提取→审查→综合→矛盾→证据→              │
│   综述总结/盲区/时间轴(并行)→语义边                 │
├────────────────────────────────────────────────────┤
│ 基础设施层  llm_client / cache / budget / config    │
│   多端点故障转移 · SQLite缓存 · 时间预算 · 配置中心  │
└────────────────────────────────────────────────────┘
```

流水线数据流（每个阶段的产出即下一阶段的输入，全部落盘可查）：

```
主题 → plan.json(检索计划)
     → papers_meta.json(论文元数据) + papers/*.pdf
     → paper_cards.json(信息卡片: 声明+逐字引用)
     → review_results.json(三级核验判定) → 幻觉率
     → final_report.md / review_table.md / citation_graph.html
     → evidence_index.json(声明→PDF页定位)
     → survey_summary.md / blindspots.md / coverage_check.json
     → timeline.json(里程碑+编年史) → relations.json(语义边)
     → conflicts.json(矛盾与张力)
```

## 三、Agent 详细说明（13 个）

| Agent | 文件 | 输入 → 输出 | 关键机制 |
|---|---|---|---|
| **规划** | planner.py (108行) | 主题字符串 → SearchPlan | LLM 分解出4-6组检索词 + 经典论文精确标题清单（这些标题不含现代检索词，供反查收录）；**领域自适应提示词**——理工用工具/基准命名、医疗用医学术语+研究设计、历史社科用伞词/同义词/时代地域限定 |
| **检索** | searcher.py (2645行) | SearchPlan → PaperMeta列表(含PDF) | 四路召回：OpenAlex影响力/相关性双路、arXiv关键词、引用链挖掘（共被引≥3判经典+雪球扩展二级挖掘）、LLM先验标题反查；RRF融合+四路加权排序(相关性45%+RRF20%+影响力15%+引用链20%)；PDF 6线程下载；OpenAlex风暴熔断；期刊论文(无arXiv编号但有OA直链)照常收录 |
| **提取** | extractor.py (309行) | PDF → PaperCard | 版面感知解析（双栏PDF按阅读序重组）、公式段落清理（符号密度>0.3剔除）、声明+原文逐字引用（防幻觉基石） |
| **审查** | reviewer.py (720行) | PaperCard → ReviewResult + 幻觉率 | ★核心创新·三级核验：①数值程序校验（声明百分比必须在摘录逐字出现，零LLM成本）②程序引用对齐（归一化精确+滑窗模糊匹配，抓伪造引用）③LLM原子事实核验（声明拆成原子事实逐条判定四选一，支持异构多模型投票——多数决+分歧标注"待人工复核"）；abstained/失败绝不计为幻觉（核验失败≠证实造假） |
| **综合** | synthesizer.py (576行) | 核验后卡片 → final_report.md + 表格 + 引用图谱 | 只采用核验通过声明生成综述；pyvis交互图谱，CDN引用替换为本地内联（断网可渲染），GBK写盘兜底 |
| **矛盾检测** | conflict_detector.py (286行) | 卡片集 → conflicts.json | 声明预筛配对 + LLM语义判断，输出直接矛盾⚡与观点张力⚖（与综合Agent并行执行） |
| **证据定位** | evidence_locator.py (501行) | 核验结果 → evidence_index.json | 把每条声明的引用定位到PDF具体页码并生成高亮截图（PyMuPDF），前端点击即穿透查证 |
| **可信问答** | qa_agent.py (291行) | 用户问题 → 回答 | 回答仅基于已核验声明池（RAG约束），无依据时明确拒答——拒绝幻觉的问答 |
| **模式助手** | mode_assistant.py (940行) | 模糊主题 → 引导词云/检索建议 | 中英对照关键词云（懒加载解释省70% token）、主题分流引导、重点词注入 |
| **覆盖分析** | coverage.py (195行) | 报告+论文清单 → coverage_check.json | K4反向校验：逐篇检查论文内容是否在报告正文出现，输出覆盖率与未覆盖清单（纯本地统计零LLM） |
| **盲区报告** | blindspot.py (134行) | 覆盖数据 → blindspots.md | 审稿人视角：自动指出报告遗漏的论文与未覆盖的研究侧面（1次LLM解读） |
| **时间轴** | timeline.py (500行) | 论文元数据+引用缓存 → timeline.json | 里程碑卡片（按年被引）+LLM自适应分段编年史（时代段），复用引用缓存零新检索 |
| **语义边** | relation_extractor.py (284行) | timeline+矛盾 → relations.json | 引用对LLM关系判定（继承/改进/对比/互补四选一+置信度），5线程并行，低置信标"待核验"，矛盾⚡边直接并入，失败率>30%降级为纯引用骨架 |

**并行工程**（2026-12-13）：检索与提取流水线重叠（PDF落盘即提取）、
审查10线程、尾部三段（综述总结/盲区/时间轴）并行、语义边5线程——
配合状态文件写锁保证线程安全。

## 四、防幻觉核验协议（答辩重点）

**统一指标口径**：
- **幻觉率** = 幻觉声明数/总数。幻觉 =（所有引用未对齐）OR（语义判定
  unsupported/contradicted）。LLM调用失败与"证据不足暂缓"(abstained)
  **绝不计为幻觉**——"核验失败"和"证实造假"是两回事。
- **引用对齐率** = 至少一条引用成功对齐的声明数/总数
- **核验成功率** = 完成语义判定的声明数/总数（管线可靠性）

**审查提示词设计**：判定字段 reason 放在 verdict 之前——让模型"先写
逐项核对的理由再下结论"，reason 成为思维链（实测拦截率从~50%提升，
对中文声明的单词级偷换尤其有效）。

**数值校验的篡改守卫**：仅当摘录完全无百分比时才程序拦截（模糊化信号）；
摘录含其他百分比时数值不符更可能是篡改，交LLM判 contradicted——避免
程序硬拦系统性吞掉矛盾类样本。

## 五、评测体系

### 测试集
`benchmarks/benchmark_cases.json`：**221条** = 200条确定性合成 + 21条真实声明。
合成器 `synthesize_cases.py` 五类八种构造（每条带构造自检）：

| 类型 | 数量 | 构造手法 |
|---|---|---|
| verbatim | 50 | 原文逐字声明（应判supported） |
| paraphrase | 30 | 同义改写（应判supported） |
| blend | 30 | 同篇两句杂交（应判unsupported） |
| nummask | 20 | 抹除全部百分比（触发数值校验） |
| numtap | 10 | 篡改数字（撞车检查后保留） |
| flip | 20 | 结论反转 |
| fakequote | 30 | 跨篇借句当引用（触发对齐拦截） |
| hyphen | 10 | PDF断词伪影恢复 |

### 指标（220有效样本，2000次bootstrap重采样取95% CI）

| 指标 | 数值 | 95% CI |
|---|---|---|
| 判定准确率 Verdict Accuracy | **69.1%** | [62.7%, 75.4%] |
| 引用对齐率 Quote Alignment | **99.5%** | [98.6%, 100%] |
| Macro-F1 | **0.559** | [0.474, 0.640] |
| 误放行率（幻觉判为可信） | 33.6% | [25.4%, 42.1%] |

### 消融实验（四模式，量化每个核验层的独立贡献）

| 模式 | 关闭组件 | 关键变化 |
|---|---|---|
| no_semantic | LLM语义核验 | Macro-F1 0.559 → **0.220**（语义层贡献最大） |
| no_alignment | 程序引用对齐 | 伪造引用误放行 33.6% → **59.7%** |
| no_numeric | 数值程序校验 | 与full一致（评测集为全文evidence；摘录级场景生效） |

评测产物在 `benchmarks/eval_results/`
（逐条结果、四模式消融、Bootstrap CI 报告，均为 JSON/MD 可直接查看）。

## 六、快速开始

```powershell
git clone https://github.com/mimimichen666/albxx.git
cd albxx
pip install -r requirements.txt        # Python 3.10+
copy .env.example .env                 # 填入LLM密钥（详见下表）
python -m uvicorn server:app --host 0.0.0.0 --port 7860
```

浏览器打开 **http://127.0.0.1:7860** → 输入具体主题 → 启动流水线
（约8-15分钟，**分段展示**：每完成一个阶段对应标签页立即点亮，
未完成段显示"生成中"，无需干等）。

| 密钥 | 说明 |
|---|---|
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | 必填，OpenAI兼容格式（智谱glm-4-flash有免费额度） |
| `VERIFIER_API_KEY` 系列 | 异构核验端点（可选，审查用不同厂商模型消除自我一致性偏差） |
| `ENSEMBLE_VERIFY=1` + `VERIFIER2_*` | 多模型投票（可选） |
| `S2_API_KEY` | Semantic Scholar（可选，缓解限流） |

> ⚠️ 主题要具体："llm"这类宽泛主题产生200+候选拖慢检索；
> "大语言模型的幻觉抑制方法"这类具体主题效果最佳。

## 七、代码结构详解

### 根目录 — 服务编排与基础设施

| 文件 | 行数 | 职责与关键机制 |
|---|---|---|
| [server.py](server.py) | 1475 | **FastAPI后端+任务管理（主入口）**。27个API端点：任务注册表(data/tasks.json持久化)、每任务快照目录(data/tasks/{id}/，终态自动归档产物)、SSE实时进度流(/stream：日志行+状态变化+**分段产物就绪事件**)、运行中任务/result返回已就绪产物子集(mtime门禁+状态文件task_id防上一次运行串台)、问答/拒答测试/综述/AI助手/证据穿透/全文搜索/Word导出/词云。三层死亡检测根治僵尸任务 |
| [pipeline_worker.py](pipeline_worker.py) | 526 | **流水线子进程**（UI启动Popen，与页面解耦）。阶段编排：规划→检索(提取池提前启动,下载↔提取重叠)→审查(10线程)→综合+矛盾(并行)→证据定位→尾部三段并行(综述总结/盲区/时间轴)→语义边(依赖时间轴)。取消标志检查、全局时间预算、状态文件**线程锁**(并行log竞态防护)、分段ready事件 |
| [config.py](config.py) | 274 | 配置中心。密钥全部从.env读（无硬编码）；LLM端点族(主/备用/核验/投票)、版面感知解析开关、LLM缓存/超时/重试、全局预算分钟数 |
| [models.py](models.py) | 418 | Pydantic数据契约。SearchPlan/PaperMeta/PaperCard/ReviewVerdict/原子事实判定等——Agent间传递的强类型结构；字段顺序即生成顺序（reason前置做思维链） |
| [llm_client.py](llm_client.py) | 457 | LLM调用统一封装。多端点客户端+冷却表（429/5xx/超时标记冷却换端点，认证错误直接切换）、SHA1消息指纹缓存键（按端点名隔离，核验与生成不串缓存）、用量统计（token/调用数/故障转移，成本分析数据源）、chat_stream流式输出 |
| [cache.py](cache.py) | 299 | SQLite缓存。LLM结果/检索结果/引用链/语义边判定分区存取，重跑同主题接近零API消耗 |
| [budget.py](budget.py) | 68 | 全局时间预算。超预算抛BudgetExceededError——防限流退避叠加导致worker病态长跑 |
| [exporter.py](exporter.py) | 610 | Word(.docx)/LaTeX导出（综述报告+表格） |
| benchmark.py | 286 | **正式基准评测**。四模式消融(full/no_semantic/no_alignment/no_numeric) + 2000次bootstrap CI + abstained协议口径处理 |
| layout_eval.py | 191 | 版面解析定向评测（双栏/公式段落识别质量） |

### agents/ — 13个Agent（每个对应流水线一个阶段）

| 文件 | 行数 | 职责与关键机制 |
|---|---|---|
| [agents/planner.py](agents/planner.py) | 108 | 规划Agent：主题→SearchPlan（检索词+经典标题清单+筛选标准）；提示词领域自适应（理工/医疗/历史社科三套策略） |
| [agents/searcher.py](agents/searcher.py) | 2645 | 检索Agent（最大单模块）。OpenAlex双路并行、引用链共被引挖掘+雪球扩展、LLM先验标题反查（标题相似度≥0.85才收录，防虚构）、RRF四路加权、PDF六线程下载、OpenAlex风暴熔断（累计429超阈值冷却）、分批LLM相关性打分；**非理工领域适配**——期刊论文(无arXiv编号但有OA直链)照常收录，医疗/历史/社科召回归零已修复 |
| [agents/extractor.py](agents/extractor.py) | 309 | 提取Agent。PyMuPDF版面感知解析（FakePage双栏重组）、公式段落三重条件清理（长度+符号密度+虚词数）、声明带逐字引用输出 |
| [agents/reviewer.py](agents/reviewer.py) | 720 | **审查Agent（核心创新）**。三级核验（数值程序校验→程序引用对齐→LLM原子事实）+页码反查索引+归一化断词恢复+异构端点/多模型投票聚合（无多数取最严+待人工复核标注） |
| [agents/synthesizer.py](agents/synthesizer.py) | 576 | 综合Agent。综述报告（只采用核验通过声明）、方法对比表格、pyvis引用图谱（vis.js本地内联+GBK兜底） |
| [agents/conflict_detector.py](agents/conflict_detector.py) | 286 | 矛盾检测。跨论文声明配对预筛+LLM语义判断，直接矛盾与张力分级输出 |
| [agents/evidence_locator.py](agents/evidence_locator.py) | 501 | 证据链穿透。引用→PDF页定位（归一化匹配）+高亮截图缓存 |
| [agents/qa_agent.py](agents/qa_agent.py) | 291 | 可信问答。检索声明池RAG+无依据拒答机制 |
| [agents/mode_assistant.py](agents/mode_assistant.py) | 940 | 模式助手。主题词云（中英对照+懒加载解释）、检索引导注入 |
| [agents/coverage.py](agents/coverage.py) | 195 | K4全覆盖反向校验（纯本地统计） |
| [agents/blindspot.py](agents/blindspot.py) | 134 | P0-1审稿人视角盲区报告 |
| [agents/timeline.py](agents/timeline.py) | 500 | 研究时间轴。里程碑/时代段/编年史+任务快照重建（旧任务补数据） |
| [agents/relation_extractor.py](agents/relation_extractor.py) | 284 | 语义边。引用对5线程并行LLM判定+缓存+置信度分级+矛盾并入 |

### static/ + assets/ — 前端

| 文件 | 行数/大小 | 职责与关键机制 |
|---|---|---|
| [static/index.html](static/index.html) | 3247 | **前端单页应用**（原生JS无框架）。14个标签页；SSE消费（日志/状态/**分段ready事件→增量渲染对应标签页**，未就绪段"生成中"占位）；vis-network星图交互（前因后果遍历面板/年代缩放/拖拽）；**里程碑「📄 原文核对」一键切到论文原文标签打开PDF第1页**（外部经典无本地PDF时明确提示）；界面紧凑化（统计条单行/iframe自适应视口/整页滚动/侧栏收起结果全屏）；证据穿透弹窗；localStorage笔记与对比阅读；词云懒加载 |
| assets/vis-network.min.js/.css | ~900KB | 图谱本地库（断网可用，无CDN依赖） |

### benchmarks/ — 评测资产

| 文件 | 行数/规模 | 职责 |
|---|---|---|
| benchmarks/benchmark_cases.json | 221条 | 正式测试集（200合成+21原始，35篇文档） |
| benchmarks/synthesize_cases.py | 317 | 确定性样本合成器（五类八种，构造即自检） |
| benchmarks/build_cases.py | 287 | 原始A/B系列案例构建 |
| benchmarks/prelabel.py | 138 | 人工标注底稿生成（半自动预标注CSV+全文包） |
| benchmarks/LABELING_PROTOCOL.md | — | 标注协议（幻觉判定口径/操作流程） |
| benchmarks/documents.json | — | 评测文档库 |
| benchmarks/labeling_prelabel.csv / labeling_template.csv | — | 标注底稿/空模板 |
| benchmarks/eval_results/ | 3份JSON | 评测产物：CI报告(220条逐条结果)/消融结果/版面评测 |

### 配置与部署

| 文件 | 职责 |
|---|---|
| [.env.example](.env.example) | 密钥配置模板（真实.env被gitignore） |
| [requirements.txt](requirements.txt) | 依赖清单 |
| [Dockerfile](Dockerfile) | HuggingFace Space部署（启动命令即uvicorn 7860） |
| [LOCAL_DEPLOY.md](LOCAL_DEPLOY.md) | 本地/Docker部署指南 |
| sync.bat / sync.ps1 | 组员一键同步工具（提交+拉取+推送） |
| .gitignore | 运行时目录(data/output/papers/evidence)与本地调试文件不入库 |

运行时生成目录（本地可见，均不入库）：`data/`（证据库JSON/任务快照/缓存）、
`output/`（报告/表格/图谱）、`papers/`（论文PDF）、`evidence/`（高亮截图）。

## 八、团队协作规范

- **main 受保护**：所有改动走功能分支 → PR → 组员合并
  ```powershell
  git checkout -b feat/你的功能
  # ...改动...
  git push origin feat/你的功能
  # GitHub 上 Create PR → Merge
  ```
- 日常小改动可用 `sync.bat`（自动提交+推送当前分支）
- **绝不提交密钥**：`.env` 已被 gitignore；新增配置一律走环境变量
- **运行时目录不入库**：papers/（数百MB PDF）、data/、output/ 都是本地生成物
- **OpenAlex 限流**：流水线执行中请勿重复点击启动（前端有运行锁），
  被封锁后需零请求冷却10分钟以上
- 提交信息用中文，说清楚"改了什么、为什么"

---

*课程项目 · 组员协作开发 · 2026年12月*
