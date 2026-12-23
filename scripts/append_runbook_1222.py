from pathlib import Path

text = """
## 8.11 2026-12-21 晚：C 折中方案落地（48h 窗口 / prompt 正文替换 / 软档限额）

### 背景
12-21 全天 27 轮、60 候选、43 拒、1 提交。实测"年龄 × note request"矩阵（contest feed 400 条、未重复候选）：

| 龄窗 | 未重复候选 | req>=1 | req>=3 |
|---|---|---|---|
| 0-24h | 39 | 0 | 0 |
| 24-36h | 17 | 0 | 0 |
| 36-48h | 25 | 12 | 1 |
| 48-72h | 47 | 25 | 4 |

结论：**note request 要攒几个小时才出现，24h 窗口内 req>=1 恒为 0**。18:39 那轮即 400 -> 龄窗砍 222 -> reach 67 / request 39 -> 0 剩余，兜底放宽到 req>=0 后又被 zero-request 守卫判死，整轮空转。

### 改动
- `.env`：`MAX_POST_AGE_HOURS` 24 -> **48**（备份 `data\\ops\\_design\\env_backup_20261221_1845.txt`）。
- `src\\note_writer\\write_note.py`（commit `7e35bbc`）：VOLUME_MODE 从"末尾追加放宽段落"改为**直接替换正文两段**（MISSING-CONTEXT-ONLY / VERIFIABILITY FIRST）。原因：正文仍写着 "REJECTED before submission"，与末尾的放宽段落自相矛盾，模型按前文硬规则拒答，实测 7 条全拒。
- `src\\note_writer\\gate.py`（commit `778de3a`）：软档滚动 24h 限额 `SOFT_NOTE_DAILY_CAP=2`，插在 tag gate 之后 fail-fast；硬错误标签（factual_error / manipulated_media / disputed_claim_as_fact / misinterpreted_satire）不受限。

### 验证
- 全量 **609 passed, 5 subtests**。
- prompt 开关实测：ON 出现 "SUSPENDED for this run"、硬规则原文消失；OFF 逐字复原旧 prompt（含 `"NO NOTE NEEDED"` 渲染正确）。
- gate 回归：给定 context 时正常 note `passed=True`；`msn.com` 被 source gate 拦；软档计数 2/2 时第三条返回 `(False, '2/2 soft notes in the last 24h')`、硬标签 `(True, '')`。
- 真实链路：对 12-21 09:41 已成功那帖再跑 research+write -> 出稿并 `passed=True`（证明替换 prompt 后仍能出稿、能过闸）。
- 线上：23:23 第一条 48h 窗口提交上线（note `2135033319649857860`，claim 0.95）；23:28 一条 403 `post_saturated`。

### 已知限制（未改）
- `attempted` 永不回收（`src\\ops\\quota.py` L247/L258）：一轮吃光窗口内全部 req>=1 后，后续轮次直接 `nothing to do`。有效轮次约 **1 次/1-2 小时**，空转轮几乎不烧 token。
- 无法在提交前预查帖子是否已被 AI note 占满：`src\\cnapi` 只有 `get_api_eligible_posts` / `submit_note` / `author_context` / `xurl_util` 四个模块，没有 notes 列表接口，只能撞 403。

## 8.12 2026-12-22 晨：白天静默档（09:00-17:00 不跑）

### 数据依据（12-19 起逐小时聚合，SGT）
| 时段 | 起草 | 出稿 | 提交 | 产出率 |
|---|---|---|---|---|
| 00-06 | 162 | 23 | 5 | 14.2% |
| 08-17 | 112 | 1 | 1 | **0.9%** |
| 18-23 | 100 | 11 | 2 | 11.0% |

feed 发帖量（按发帖本地小时归一）：07 点 0.6 条/天（全周最低），14-16 点 1.8-2.0 条/天；20-21 点 4.6-5.4 条/天。原因：feed 以美区为主，SGT 白天对应美东深夜。

### 改动
`NoteRefiner-Fill` 触发器由"1 条 24h 每 30 分钟"改为两条按日重复（脚本 `scripts\\apply_quiet_hours_20261222.ps1`）：

| 触发 | 起始 | 间隔 | 持续 | 覆盖 |
|---|---|---|---|---|
| A | 17:09 | PT30M | PT7H | 17:09 -> 00:09 |
| B | 00:09 | PT30M | PT8H51M | 00:09 -> 08:39 |

设置全部保留：`StartWhenAvailable=True`、`ExecutionTimeLimit=PT3H`、`MultipleInstances=IgnoreNew`、`RestartCount=2/PT5M`、`LogonType=Interactive`。00:09 两条触发器同时命中时由 `IgnoreNew` 丢弃第二实例。

### 验证
- `triggerCount=2`；按参数展开未来 4 天，落在 **09:00-17:00 的触发数 = 0**，最长空档 **8.50h（08:39 -> 17:09）**。
- 07:39 在新触发下正常跑完（`rc=0`，`missed=0`）；17:09 首轮恢复后抓到 20 个候选（静默前同条件为 0-1 个），说明白天停跑让供给有时间积累。

### 回滚
```
Register-ScheduledTask -TaskName NoteRefiner-Fill -Xml (Get-Content 'data\\ops\\_design\\task_backup_20261222.xml' -Raw) -Force
```
"""

path = Path(r"D:\桌面\Writing Agents for Community Notes\RUNBOOK.md")
old = path.read_text(encoding="utf-8")
if "## 8.11 2026-12-21 晚" in old:
    print("already appended; skip")
else:
    path.write_text(old.rstrip() + "\n" + text, encoding="utf-8")
    print("appended")
print("lines:", len(path.read_text(encoding="utf-8").splitlines()))
