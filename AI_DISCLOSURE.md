# AI 使用披露（AI Use Disclosure）

本文件如实说明本作品在开发与运行中使用的生成式 AI 工具、用途、人工监督与边界，
对应赛事 owner 项 `ai_disclosure`。所有陈述均可对照 `note-writer/src/main.py` 与
`note-writer/src/offline/` 下脚本复核。

## 1. 使用的模型与用途

产品通过统一的 provider 抽象调用大语言模型，用于**为 Community Notes 请求帖起草
说明性 note（社区注释）草稿**。可用 provider 与默认模型（`src/main.py::_provider_model`）：

| provider | 默认模型 | 用途 |
|---|---|---|
| xai | grok-4.3 | 根据帖子上下文起草 ≤280 字符的 note 草稿（URL 不计入字数，与 gate.py 1..280 同一口径） |
| deepseek | deepseek-flash | 同一接口的备选底座 |
| qwen | qwen-plus | 同一接口的备选底座 |
| **openweight（正式提交路径，双档 bonus）** | **qwen3.8-27b**（Dense 27B：总=激活=27B，Apache-2.0 开源权重） | 通过百炼 OpenAI 兼容端点调用开权重模型，争取 ≤50B active $2,000 与 ≤50B total $1,000 两项 bonus |

**当前生效配置**：`LLM_PROVIDER=openweight`、`OPENWEIGHT_MODEL=qwen3.8-27b`（`.env`，2026-11-30）。
下表 35b-a3b 口径为已弃用支线的历史记录，保留供审计追溯，**不代表当前提交模型**。

模型仅用于**生成 note 草稿文本**；评分校准（evaluate_note 硬底线 -2.5、软目标 -1.5）、
选贴排序、闸门判定、统计回归等均由本产品自己的确定性代码实现，不由上述模型决定。

### openweight 支线的模型尺寸与来源（code audit 可核）

- **当前模型 Qwen3.8-27B**：Dense 总参数 **27B**、激活参数 **27B**，同时满足官方
  ≤50B active 与 ≤50B total 两档 bonus。声明与判定逻辑在
  `note-writer/src/note_writer/model_size.py`（`DEFAULT_MODEL_ID=qwen3.8-27b`，
  双档 `verified=True`），验收在 `note-writer/src/offline/verify_openweight.py`
  与 `verify_bonus_declaration.py`（含超尺寸反例）。
- 参数量外部来源：`https://huggingface.co/Qwen/Qwen3.8-27B` 官方模型卡正文
  **Number of Parameters: 27B**、架构 Dense、许可 Apache-2.0、权重公开可审计。
  **冲突口径并排保留**：HF 页面元数据记为 28B params；两值均 < 50B，不影响双档判定。
- 端点：`https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions`（百炼北京），
  本轮用现有百炼 key 实测 `qwen3.8-27b` HTTP 200 且能真实产出 note、grounding 通过。
  旧支线 `qwen3.5-35b-a3b`（总 35B / 激活 3B）与 `qwen3-30b-a3b`（端点 404）均已弃用。
  非默认模型须另行提供 code audit 证据，`model_size.from_env()` 对非默认模型一律
  `verified=False`，不自证合规。
- **审计边界（如实标注）**：本支线验证的是**模型权重尺寸 + 开源许可**（code audit 可查模型
  ID 与上述来源）；采用百炼托管端点不等于自托管，尺寸证据不能替代官方对"参赛者实际使用
  open-weight 模型"的最终裁定，赛前申报时须如实写明模型 ID 与托管方式，不隐瞒。
- 该模型本身**无内置联网**：来源 URL 由管线外接检索层在写注前注入，模型只被允许复用
  注入的真实 URL，离线 override 禁止其编造 URL 或假装搜索。检索层由
  `note_writer/research.py` 与 `note_writer/search_providers.py` 组成：结构化通道为
  Bing News RSS 与 PolitiFact / FactCheck.org / LeadStories 站内检索，每条来源必须过
  query 相关性校验；通用 HTML 搜索（DDG）与 X API recent search 仅作附加/兜底。
  检索失败返回空结果并显式写 `search_unavailable`，不伪造、不放宽 grounding 闸门，
  HTTP 200 预检与 URL gate 判据完全不变。
- **全期不变义务**：官方要求整个计分期满足模型尺寸限制；换成更大模型即失去 bonus
  资格。赛前声明为 qwen3.8-27b，计分期全程不得改用超档模型。
- **赛前申报状态：用户口头确认已完成（2026-11-30，程序侧无法核验）**。官方要求计分期
  开始前申报尺寸、全程合规、code audit 验证；本作品未持有赛事系统回执，最终以官方
  code audit 裁定为准，不以代码或文档声明替代。

## 2. 生成流程与人工监督

1. 选贴：用官方 `batSignals` 的"选贴时可得"信号（连续 suggestion 计数）对请求帖排序，
   **宽取帖后按当日剩余配额取 Top-K 全交**（coverage-first，官方主指标为计分期 CRH 总数）；
   该排序的有效性已在 `src/offline/backtest_selector.py` 上做全量回测，
   并如实披露产品口径样本外 Top-500 lift 2.177 [1.891–2.473] / AUC 0.6379（旧 feed 口径，
   12 月 feed 更新后无法重算，见 SUBMISSION.md §5.1；达既定
   判据 1.5 / 0.55；已废弃的二值口径 1.185 仅作对照）。
2. 起草：模型输出结构化 note 草稿，字段含摘要与来源；provider、model 写入运行遥测。
   best-of-N 候选排序由本产品自己的确定性键完成：claim score 分档为主轴，
   同分档内依次看原纠错信号、广义纠错信号、独立外部来源数、非独立弱来源降权等次级信号。
   弱来源降权只作用于**同一 claim 分档内**（`WEAK_SOURCE_RANK=false` 可一行回滚），
   依据是 89/103/104/109 四套真实 test-mode 评分快照上同档 High-first
   7→10 / 12→15 / 12→15 / 12→15 且零倒退，详见 `WEAK_SOURCE_RANK_DECISION_20261207.md`；
   它不改变任何闸门、提交数或模型。12/12 live 回执出具后须重新验证该假设。
3. 自动闸门：字数（1..280，URL 不计）、数字接地（**无上下文 fail-closed 拒绝**）、
   tone/骚扰预筛、URL 可达性（**admission 期逐链接只认 HTTP 200**；live 期容忍拒 bot 页面）、
   claim score **硬底线 -2.5**（软目标 -1.5 仅参与候选排序，不再作跳过阈值）、
   quota 幂等与 65/天硬上限，逐条拦截；被拦截的草稿不进入提交。
4. 人工监督：闸门设计为"人工步骤后置"——机器先完成草稿与自动校验，最终提交前保留
   人工复核位；`TEST_MODE` 默认开启，dry-run 阶段不向计分 API 真实提交。
5. 可追溯：每次运行写 telemetry / runlog / snapshot，记录 provider、model、时间与结果，
   可用 `write_run_report` 渲染为可核报告。
6. Admission 飞轮（2026-11-28 新增）：`src/check_flywheel.py` 从真实 test-mode evaluator
   回执（`GET /2/notes/search/notes_written`）算代理质量率，给 `DAILY_NOTE_CAP` 建议
   （无回执 HOLD、低质量 LOWER、高质量且样本足才 RAISE 到 ≥5/day（周线 35/7）、封顶 65）。
   **输出仅为建议，永不自动改 cap**；阈值是产品规则（HIGH≥0.6 且 n≥30），不是官方公开值。

## 3. 数据来源

- 开发与回测使用 X / Community Notes **官方公开数据集**（notes、noteStatusHistory、
  ratings、batSignals 等 zip），不含任何私有或越权抓取数据。
- 模型 API 凭据通过环境变量注入、加入 gitignore，不写入代码或提交历史；曾泄露的
  凭据已作废。

## 4. 边界与不声称事项

- 本作品**不声称**官方 CRH 结果、median note intercept 官方值或任何赛事名次。
- 披露中的"中位 intercept / time-to-CRH / CRH 率"均为公开数据上的**历史离线代理或对照
  水位**，不是本产品计分期实测；dry-run 未连计分 API。
- AI 生成的 note 草稿为辅助性质，最终内容责任由提交者承担。
- openweight 支线的质量率来自 test-mode evaluator 分桶（代理信号），**不是官方 CRH rate**；
  计分期真实 CRH、名次与领奖资格赛前均不可实测，飞轮不给"已达标"结论。
- 当前 `LLM_PROVIDER=openweight`（正式路径）；默认模型为实测可产出 note 的
  `qwen3.8-27b`，端点参数量证据与离线验收均完成。赛前尺寸申报由提交者完成，
  不以代码存在冒充"已可拿奖"。真实 dry-run 产出见 `DELIVERY_PLAN §12`（本轮落盘）。
- 真实 test-mode 提交已闭环（2 条 note_id 见 owner_work.json / DELIVERY_PLAN §10），
  但 evaluator 分桶与飞轮建议都是代理信号，不是官方 CRH rate；计分期资格与名次赛前
  不可实测。
