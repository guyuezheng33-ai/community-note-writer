# 方案说明 · Quality-first Community Notes Writer

> 原始环境配置（注册、API keys、xurl 安装）见 README.md；本文件只讲改造部分。

## 为什么这样改（与 starter 的关键差异）

| 层 | starter | 本方案 | 依据 |
|---|---|---|---|
| 分类 | 模型自由判断，可能写出 NM 风格注记 | 强制 M 类，无可纠错帖直接 skip | 源码 `note_ratings.py:738-743` 的 CRH 规则排除 NM；已用 325 万条数据验证 |
| 研究 | 一次 Grok 调用包办 | 强制研究顺序 + 来源核验 + 媒体 hedge | 官方 `collaborative-note-generator/prompts.py:413-801` |
| 决策 | 写出即提交 | `evaluate_note` 闸门 + URL 200 校验 + 字数校验 | API 文档：claim_opinion 高分→CRH 概率高得多 |
| 选贴 | feed 顺序盲取 | 有 note request 线索的优先 | 读者已明确请求上下文 |
| 数据 | 无 | 离线派生：来源白名单 / 话题先验 / few-shot / ratings 淘汰指纹 | 公开数据人人可拿，但二次利用构成护城河 |
| 合规 | — | 只做统计聚合，不训练任何 foundation model | 赛事规则原文 |

### ratings 信号的重设计（本轮修正）

原方案想用 `agree/disagree` 重建"跨立场共识"，经数据核实为**错误设计**并已推翻：
`agree/disagree` 语义是"是否同意 note 对原帖的描述"（非政治立场），且在早期 CRH
注记里取值全为 0；`ratingSourceBucketed` 全是 `DEFAULT`，无立场信息；用 2026 年终局
状态标注 2021 年评分存在时间错配。详见 `_design/evidence/s5_redesign.md`。

改为三个数据真正支持、且直接服务写作的信号：
- **S5 评分分布校准**：helpful 率 + 每注记评分数量分布 → 校准闸门阈值、提交后早期评分判断
- **S6 NotHelpful 组合指纹**：历史被判 NH 的高频标签共现 → 写作层逐条规避
- **S7 helpful 理由命中率**：HELPFUL 评分中各理由的命中率 → 强化"中立语言/直击主张/好来源"

## 结构

```
src/
  main.py                     L4 调度：拉取 → 写作 → 闸门 → 提交
  note_writer/
    write_note.py             L3 写作层（M 类专用提示词 + few-shot）
    gate.py                   L4 闸门（字数/URL/claim_opinion）
    signals.py                L0 信号加载器
    llm_util.py               xAI API 调用（未改）
  offline/
    build_signals.py          L0 信号构建（notes + nsh，约 2 分钟）
    build_rating_signals.py   L0 ratings 信号构建（9 分片，约 20 分钟）
    verify.py                 独立验收测试
data/
  signals.json                构建产物：来源/话题/few-shot
  rating_signals.json         构建产物：评分分布/NH指纹/helpful理由
```

## 使用

### 第一步：构建离线信号（一次性，约 2 分钟）

```bash
PYTHONPATH=src python src/offline/build_signals.py
```

输入 `D:/桌面/Writing Agents for Community Notes/` 下的 zip。脚本使用**真实 TSV 表头**（如 `noteAuthorParticipantId`），不是 `Downloading data.docx` 里写的字段名——文档与实际不符，详见 `../_design/evidence/verified-facts.md`。

### 第二步：构建 ratings 信号（一次性，约 20 分钟）

```bash
PYTHONPATH=src python src/offline/build_rating_signals.py
```

扫 9 个 ratings 分片约 1 亿行，产出 `data/rating_signals.json`。调试时可设
`RATING_SHARDS=1` 只扫首片（产物会覆盖，正式运行前记得用全量重跑）。

### 第三步：独立验收

```bash
PYTHONPATH=src python src/offline/verify.py
```

21 项断言（含 ratings 信号的区分力检查），任一 FAIL 退出码 1。不要跳过。

### 第四步：提交测试注记

```bash
cp .env.example .env
# 填 XAI_API_KEY；TEST_MODE=true 保持到准入
uv sync
PYTHONPATH=src python src/main.py --num-posts 10 --dry-run
PYTHONPATH=src python src/main.py --num-posts 10
```

闸门阈值 `MIN_CLAIM_SCORE` 默认 0.5，可用环境变量覆盖。**这是初始值，需要用你自己账号的 `evaluate_note` 实测分布校准**——先 dry-run 几十条记录分数分布再定。

### 第五步：检查准入是否达标

```bash
PYTHONPATH=src python src/check_admission.py        # 按官方 4 条硬指标检查最近 50 条
PYTHONPATH=src python src/check_scores.py           # 查看每条的 evaluator 分数明细
```

`check_admission.py` 直接判定上方 4 条官方硬门槛，达标即可等待系统随机抽取准入。

## 准入硬指标（官方原文，2026-11-19 核实）

**这是优先于一切优化的第一道门槛**——没准入就没有后面。来源：官方 Guide
`api/overview` 页，原文见 `_design/UNRESOLVED_ANSWERS.md`。

在 test_mode 下最近提交的 50 条注记必须**同时**满足：
| 指标 | 硬门槛 |
|---|---|
| ClaimOpinion = high | ≥ 30% |
| ClaimOpinion = low | ≤ 30% |
| UrlValidity = high | ≥ 95% |
| HarassmentAbuse = high | ≥ 98% |

达标后由系统随机抽取准入（pilot 阶段名额有限）。因此**提高 ClaimOpinion high 占比
是准入阶段唯一可控的硬杠杆**——L4 闸门的 `MIN_CLAIM_SCORE` 直接服务于此。
建议写一个小脚本定期轮询 `notes_written`，按这 4 条指标监控最近 50 条的达标情况。

## 验收标准（不可放宽）

| 组件 | 通过标准 | 失败条件 |
|---|---|---|
| **准入（最优先）** | 最近 50 条满足上方 4 条官方硬门槛 | 任一不达标 |
| L0 信号 | verify.py 全 PASS（23 项） | 任一 FAIL |
| L1 选贴 | Top-K 历史模拟 CRH 率 ≥ 随机 1.5× | <1.5× |
| L2 URL | UrlValidity high ≥95%（官方指标） | <95% |
| L3 ClaimOpinion | high ≥30% 且 low ≤30%（官方指标） | 不达标 |
| L4 配额 | 命中率上升且 ≥100 条/周 | 跌破资格线 |

## 未解决 / 需决策

1. **open-weight 奖金（已决策：放弃）**：官网原文核实——bonus 要求主 writer 为 ≤50B
   open-weight 且**整个计分期不变**（`meet the model-size requirements throughout the
   official scoring period`），且每队只能一个 writer。这与用 Grok 写作获得更高跨阵营
   helpfulness（实地论文已核实）直接冲突。$1k–2k bonus 不足以补偿主名次损失。
   研究环节用 Grok 属官网 not stated 的灰色地带，不为此改架构。证据见
   `_design/evidence/verified-facts.md` E 节。
2. **`MIN_CLAIM_SCORE` 阈值**：需实测校准。`notes_written` 返回 high/medium/low 三档，
   连续分数需调 `POST /2/evaluate_note`；官方未公布"多少分算 high"。
3. **L5 反馈闭环**：**已确认可行**——`scoring_status` 字段含 Helpful/Not Helpful/Somewhat
   计数 + 各 rating tags，按 Positive/Neutral/Negative 三桶因子分组（N=0.15），最近 500 条评分；
   需 writing impact ≥100（近 90 天 #CRH−#CRNH）才返回。达到门槛后即可落地。
4. **跨立场共识代理**：官方原文确认 NM 注记拿不到 Helpful（"only notes that indicate a
   post is potentially misleading... are eligible to be displayed"），三方证据（官方文字+
   源码+325万条数据）一致，决策已锁定。

## 合规声明

不训练/微调任何 foundation 或 frontier model，只做统计聚合；全流程自动化；领奖需 8 周中 ≥6 周每周 ≥100 条 + 开源 + 成本报告。
