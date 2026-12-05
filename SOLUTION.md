# 方案说明 · Quality-first Community Notes Writer

> 环境配置（注册、API keys、xurl 安装）见 SETUP.md / README.md；本文件只讲竞赛得分点与改造部分。

## 一、得分点地图（官网原文，2026-11-20 重新抓取核实）

**官网没有「工程难度」这个独立评分项**。技术打磨的回报必须落到下面这些可测量指标上，
不为堆复杂度而堆复杂度。

| 得分点 | 官方原文 | 工程杠杆 | 状态 |
|---|---|---|---|
| 主指标 | `Total number of notes that reach CRH` | 覆盖 × 命中率 × 配额利用 | 已核实 |
| Tie-break 1 | `Fewer total notes submitted` | 闸门宁缺毋滥，绝不凑数 | 已核实 |
| Tie-break 2 | `Higher median note intercept` | 早提交、优先高曝光帖（评分越多，intercept 越不被正则收缩） | 已核实（论文脚注 2） |
| 榜单附带 | `median time to CRH`、CRH rate、媒体帖的 CRH rate 与 note count | 时间戳审计、媒体帖标记 | 已核实 |
| 准入 | 最近 50 条 test notes 四条线，**达标后随机抽取** | `ops/admission.py` + 预筛闸门 | 已核实 |
| 配额 | 竞赛硬上限 `65/day`；新 writer `10/day`，随 CRH 率缩放 | `ops/quota.py` | 已核实 |
| 领奖门槛 | 8 周里 ≥6 周每周 ≥100 notes + 开源 + write-up | `ops/eligibility.py` 每 run 打印 week k/8 · n/100 + 节奏/断更/cap 预警 | 已核实 |
| Write-up | `design, findings, hardware required and operational costs` | `ops/telemetry.py` 客观 token/调用审计 | 已核实 |
| 代码审计 | `Code audit ensures compliance` + 模型尺寸核验 | 密钥不入库、模型声明一致 | 已核实 |
| 额外机会 | Parallel 为 finalist agents 提供 `$5k credit` | 使用条件未公布，不为此改架构 | **未核实** |

**关键推论（2026-11-28 修正）**：主指标是计分期 CRH **总数**（"agents win by
improving coverage"），「更少提交」只是 tie-break 1（总数打平才用）。因此策略是
**配额内 Top-K 全交 + 闸门保质量**：硬底线拒明确差 note 保住配额与 tie-break，
但不再把「少提交」当主目标压量。旧推论「多写几条碰运气是负分」只在 CRH 总数
打平时成立，已按官方原文翻正。

### 与旧记录的差异（冲突项并排保留，不静默覆盖）

- 旧记录写「`$200+ in Grok API credits per team`」；本轮官网为
  `$500–1k in X API credits` + `$200+ in Grok API credits`。组委会邮件具体化为
  `$500 X API voucher` + `$67 Grok 现在 / $133 计分轮`。三者一致，无冲突。
- 旧记录未包含「65/day 竞赛硬上限」与「每天约 200 条 feed」，本轮补上。
- 旧记录写「研究环节用 Grok 属 not stated 灰色地带」——**已证伪**。官网原文
  `Teams may use any model and any tools.` + `You may still use any model you like.`
  研究/工具环节用任何模型完全合规；限制只针对 open-weight bonus 资格本身。

## 二、与 starter 的关键差异

| 层 | starter | 本方案 | 依据 |
|---|---|---|---|
| 分类 | 模型自由判断，可能写出 NM 风格注记 | 强制 M 类，无可纠错帖直接 skip | 源码 `note_ratings.py:738-743` 的 CRH 规则排除 NM；325 万条数据验证 |
| 研究 | 一次 Grok 调用包办 | 强制研究顺序 + 来源核验 + 媒体 hedge | 官方 `collaborative-note-generator/prompts.py:413-801` |
| 决策 | 写出即提交 | 字数 → 每个 URL 实测可达（200 或"存在但拒 bot"的 401/403/405/429；404/5xx 才算死链）→ 中性语言预筛 → `evaluate_note`，best-of-N（默认 3）择优 | 官方三个 evaluator 的判定方式 |
| 选贴 | feed 顺序盲取 | 连续 suggestions 数量排序 | 119,516 条时间切分回测：产品口径 holdout Top-500 lift **2.177** [1.891–2.473]、AUC 0.6379（达标，**旧 feed 口径**；12 月 feed 更新后无法重算，见根目录 SUBMISSION.md §5.1）；旧二值口径 1.185 仅作对照 |
| 运营 | 无 | 65/day 硬上限、每帖幂等、在途名额预留、50 条滚动窗口、JSONL 成本审计 | 官网配额/准入/write-up 规则 |
| 数据 | 无 | 离线派生：话题先验 / few-shot / ratings 淘汰指纹 | 公开数据的统计聚合 |
| 合规 | — | 不训练任何 foundation model；全流程自动化，无 per-note 人工介入 | 赛事规则原文 |

### ratings 信号的设计边界

不能用 `agree/disagree` 重建「跨立场共识」：其语义是「是否同意 note 对原帖的描述」而非
政治立场，且在早期 CRH 注记里取值全为 0；`ratingSourceBucketed` 全为 `DEFAULT`；用 2026
年终局状态标注 2021 年评分存在时间错配。证据见 `_design/evidence/s5_redesign.md`。

改用三个数据真正支持的信号：
- **S5 评分分布校准**：helpful 率 + 每注记评分数量 → 校准闸门阈值
- **S6 NotHelpful 组合指纹**：历史被判 NH 的高频标签共现 → 写作层逐条规避
- **S7 helpful 理由命中率**：强化「中立语言 / 直击主张 / 好来源」

## 三、结构

```
src/
  main.py                     拉取 → 选贴 → 写作 → 闸门 → 配额 → 提交 → 审计
  check_scores.py             test-mode 注记与 evaluator 分数
  check_admission.py          准入四指标 + 缺口/边际增益规划
  cnapi/                      X API（候选帖、提交、xurl）
  note_writer/
    write_note.py             L3 写作层（M 类提示词 + few-shot + ratings 约束）
    gate.py                   L4 闸门（字数 / URL 实测 / tone / evaluate_note）
    signals.py                L0 信号加载
    llm_util.py               xAI / DeepSeek provider、重试、token 记账
  ops/
    admission.py              50 条滚动窗口：唯一判据源、缺口模拟、再写一条的预测
    quota.py                  日配额、幂等、在途预留、周计数
    telemetry.py              JSONL 成本与运行审计（单价未配时不出具美元金额）
    withdraw.py               DELETE /2/notes/{id} 封装，默认 dry-run、默认不接入
  offline/
    build_signals.py / build_rating_signals.py / backtest_selector.py
    verify*.py                 8 套独立验收，合计 134 项断言
data/
  signals.json / rating_signals.json
  ops/                        gitignored 运行时状态与审计日志
```

## 四、使用

### 1. 构建离线信号（一次性）

```bash
PYTHONPATH=src python src/offline/build_signals.py          # 约 2 分钟
PYTHONPATH=src python src/offline/build_rating_signals.py   # 约 20 分钟
```

输入项目根目录下的 zip。脚本使用**真实 TSV 表头**（如 `noteAuthorParticipantId`），
不是 `Downloading data.docx` 里写的字段名——文档与实际不符，见
`../_design/evidence/verified-facts.md`。调试可设 `RATING_SHARDS=1`，正式前须全量重跑。

### 2. 独立验收（改提示词或闸门前后必须重跑）

```bash
for f in src/offline/verify*.py; do .venv/bin/python "$f" || exit 1; done   # Windows: .venv\Scripts\python.exe
```

任一 FAIL 退出码 1。不用上一次的结论证明这一次。

### 3. 启动 writer

```bash
cp .env.example .env
uv sync
.venv\Scripts\python.exe src/main.py --num-posts 50 --dry-run   # Windows shipped venv；POSIX 用 .venv/bin/python
.venv\Scripts\python.exe src/main.py --num-posts 50            # TEST_MODE=true，宽取帖后按剩余配额 Top-K 提交测试注记
.venv\Scripts\python.exe src/check_admission.py --budget        # 四指标 + 还差几条
```

- `DAILY_NOTE_CAP=10`：新 writer 官方起始 10/day；代码始终再截断到 65/day 硬上限。
- `--candidates N`：每帖生成 N 份草稿，用 `evaluate_note` 选最高分。默认取 `.env` 的 `N_CANDIDATES`（当前 **3**，每帖 3 次 LLM 调用），命令行可覆盖。
- `--no-sync`：跳过 `notes_written` 对账（省一次 API 调用，正常不要加）。
- 每次运行结束打印当日配额用量、**领奖资格线状态（week k/8 · n/100、节奏/断更/cap 预警）**、
  审计日志路径与累计 token；单价未配置时明确显示
  `prices NOT set`，不输出猜测的美元金额。

**两个 provider 的能力边界不可混为一谈**：

| | `LLM_PROVIDER=xai` | `LLM_PROVIDER=deepseek` |
|---|---|---|
| 联网研究 | 有 `web_search` / `x_search` | **无**，只能复用 feed 里已有的 URL |
| 用途 | 正式提交、拿 CRH | 只验证流水线，不产出可提交 note |
| 拒答行为 | 证据充分时写 note | 主动拒答（禁止编造 URL / 假装搜索），这是正确结果 |

离线验收判的是「拒答合法、零编造 URL、给定真实证据时能产出合格格式 note」，
**不是**「产出 N 条可提交草稿」。真实草稿验收须在 Grok credits 到账后独立重跑。

`MIN_CLAIM_SCORE=-1.5` 已于 2026-11-25 用本账号 `POST /2/notes/evaluate` 的
8 个真实分数样本校准（好事实 note -0.89/+1.02；观点/无关/无来源 -5.8..-3.07），
边界与 14 项可拒绝验收固化在 `verify_score_calibration.py`。**官方 API 文档未给阈值
或范围**，此值仅对本账号有效，换账号须重测。校准后 8 帖 dry-run 产出
3 条通过闸门的真实草稿（URL 全部实测 HTTP 200），证据见
`_design/evidence/round6_xai_activation_and_calibration.md`。

## 五、准入与配额运营

官方原文：在 test_mode 下**最近提交的 50 条**注记必须同时满足：

| 指标 | 硬门槛 |
|---|---|
| ClaimOpinion = high | ≥ 30% |
| ClaimOpinion = low | ≤ 30% |
| UrlValidity = high | ≥ 95% |
| HarassmentAbuse = high | ≥ 98% |

达标**不等于**获得发布权：X 在达标的 writer 中随机抽取，随后邮件通知。收到通知前
保持 `TEST_MODE=true`。`check_admission.py --budget` 输出当前窗口、保守口径
（`--denominator full_window`）、还需多少条全 high 才能达标、以及再写一条全 high 后的
预测；`high_shortfall` 用窗口滚动数学计算，会正确计入「老的低分 note 被挤出」带来的增益。

**运营约束**：
- 每帖只能提交一次。`ops/quota.py` 以 `notes_written` 为权威记录对账，本地只作缓存。
- 在途名额预留 `reserve/commit/release` 保证并发 worker 不会双双越过日上限；
  预留状态只存在内存，不落盘，避免崩溃后 post 被永久误锁。
- `weekly_counts()` 直接对应「≥100 条/周、8 周里 ≥6 周」的领奖门槛。
- `DELETE /2/notes/{id}` 已封装但**不接入自动流程**：官方未说明撤回是否影响 50 条窗口，
  用撤回刷指标属于对规则的不诚信解读。

## 六、验收标准（不可放宽）

| 组件 | 通过标准 | 失败条件 |
|---|---|---|
| 准入 | 最近 50 条满足四条官方硬指标 | 任一不达标 |
| L0 信号 | verify.py 23 项全 PASS | 任一 FAIL |
| L1 选贴 | Top-K 历史模拟 CRH 率 ≥ 随机 1.5× | <1.5× |
| L2 URL | UrlValidity high ≥95% | <95% |
| L3 ClaimOpinion | high ≥30% 且 low ≤30% | 不达标 |
| L4 配额 | 命中率上升且 ≥100 条/周 | 跌破资格线 |
| 离线模式 A | 拒答合法、零编造 URL、给定真实证据能产出合格格式 note | 编造 URL / 拒答夹带 note |
| 真实草稿 B | Grok credits 到账后 dry-run 产出可提交草稿 | **未执行不得记为通过** |
| 运营层 | 65/day 边界、重复 post、跨天重置、非 200 URL、疑似密钥写入等反例均被程序拒绝 | 任一反例未被拒绝 |

验收 A/B 必须分开：A 已 PASS，B 待 credits，报告里禁止预填结果。

## 七、未解决 / 需决策

1. **open-weight bonus（2026-12-01 口径已更新）**：当前正式配置已切到 openweight 支线
   主模型 `qwen3.8-27b`（Dense，总参数=激活参数=27B，同时满足 ≤50B total 与
   ≤50B active 两档）。注册表单该题 `Do you plan to qualify for a model size bonus prize?`
   **应选 `Yes, with <50B total parameters (e.g. ... Qwen3.8-27B)`**——该选项原文直接点名
   了本模型；官方说明 `You can change any election before the official scoring period begins`。
   旧的「表单选不」是 11-19 未定模型时的历史建议，已废弃，勿照此填写。
   未核实点：「open-weight 模型通过托管 API 调用」是否满足 `using an open-weight model`
   （官网只说 open-weight，未说必须 self-host），若要争取须邮件
   `noteagents@googlegroups.com` 确认。
2. **`MIN_CLAIM_SCORE` 阈值**：官方未公布「多少分算 high」；本账号已实测校准为 -1.5
   （见第五节），但**换账号仍须重测**——好 note 绝对分因帖而异，不可照搬。
3. **L5 反馈闭环**：`scoring_status` 结构已确认（Helpful/NotHelpful/Somewhat 计数 + rating
   tags + Positive/Neutral/Negative 三桶因子，最近 500 条评分），但需 writing impact ≥100
   才返回。达到门槛后可落地「未达 CRH 的 note 在 1h/3h 重跑」的 Revision Queue。
4. **准入分母口径（未核实）**：不足 50 条时按比例算实际条数还是按 50 算，官网未写。
   代码默认实际条数，同时输出 full_window 保守值；如需确定答案应邮件组委会。
5. **日界时区（未核实）**：代码按 UTC 计日，官方未说明时区；若实际按其他时区，
   需调整 `utc_day()`。
6. **撤回影响窗口（未核实）**：见上，故不接入自动化。
7. **跨立场共识代理**：官方原文确认 NM 注记拿不到 Helpful，三方证据一致，决策已锁定。

## 八、人工操作清单（已压到最少，且全部放在最后）

按时间顺序，除这两项外全部由 writer 自动完成：

1. **兑换 X API voucher**（唯一有硬时限）：`console.x.com → Credits → Redeem Voucher`，
   输入组委会邮件里的码。须在收到邮件后 30 天内领取，credits 90 天过期。
2. **等 Grok credits 到账后建 key**：24–48 小时内在 `console.x.ai → API Keys` 创建
   `XAI_API_KEY`，交给工程方写入 `.env`；随后把 `LLM_PROVIDER` 切回 `xai`。

之后由工程方执行：dry-run 验收 B → 按 10/day 提交 test notes → 用
`check_admission.py --budget` 盯 50 条窗口 → 达标后等组委会准入邮件 → 收到邮件才把
`TEST_MODE` 改为 `false`。

**合规红线**：官方规则 `No human may write or edit individual notes ... or select individual
notes for submission`。因此不要对单条草稿给逐条修改意见，也不要人工挑帖；只看聚合统计
与验收结果。Discord 与 `noteagents@googlegroups.com` 属于信息渠道，非必需步骤。

## 九、合规声明

不训练/微调任何 foundation 或 frontier model，只做统计聚合；全流程自动化，无 per-note
人工介入；每帖一条 note，1–280 字符且含可访问来源 URL；领奖需 8 周中 ≥6 周每周 ≥100 条
+ 开源 + 含成本报告。

## 十、结论边界

本工程产出的是**带来源的 note 草稿与可复核的聚合统计**，不是通用事实核查结论：

- **不保证单条 note 达到 CRH**。`evaluate_note` 返回的是 API 分数，官方未定义阈值、
  范围或正负含义；`-1.5` 只是本账号在 8 个真实样本上的校准值，换账号必须重测。
- **选贴器指标只在「写过 note 的 feed 帖」交集上成立**（真实样本 119,516 条），
  不外推到全部 feed 帖——未写 note 的帖子没有 CRH 标签，不能充当反例。
  **现选贴器（产品口径 = 连续 suggestions 计数）在真实数据上达既定判据**：时间切分
  holdout AUC=0.6379 [95% CI 0.6294–0.6466]、Top-500 lift=2.177 [95% CI 1.891–2.473]
  （n=35,855），样本内 AUC=0.6273 / lift=2.384；等权 baseline 在同一 holdout 上
  AUC=0.5000 / lift=1.140 [95% CI 0.775–1.231]。连跑两次输出逐位一致（并列分数按
  「最早曝光 + tid」排序）。**已废弃的二值口径**（`2×(sugg>0)+1×(src>0)`）样本外只有
  AUC=0.5578 [0.5504–0.5649] / lift=1.185 [0.964–1.435]，仅作改进来源对照，
  不得用它代替产品结论。离线达标不等于计分期实测，仍不得据此声称 CRH 提升。
- **样本外结论以 holdout 为准**：按最早曝光时间切分的前后段不重叠；若 holdout 的
  AUC / Top-500 lift 不达判据，或与样本内结论翻转（FLIP），样本内的有效性结论
  不外推。等权 baseline 的 AUC 恒为 0.5、lift 期望为 1.0，用来判定是否真的优于随机。
- **provider 能力不可混用**：open-weight 档不真联网，不得用其生成带 URL 的 note；
  只有具备检索能力的 provider 可走联网路径。
- **配额与准入按官方硬上限执行**：65/day 是上限而非目标。不足 50 条时的窗口分母、
  日界时区、撤回对窗口的影响官方未写明，代码取保守口径，不把这些未核实项写成结论。
