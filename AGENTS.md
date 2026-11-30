# AGENTS.md — 仓库工作约定（Codex / 其它智能体）

> 本文件对**所有在本仓库内工作的智能体**有效；Claude Code 读 [`CLAUDE.md`](CLAUDE.md)，两份正文一致。

## 跑批前必须找用户确认

**任何会真正调用被测系统或裁判（花钱）的跑批，开工前必须先问用户，把选项摊开让用户选。**
不要因为我们有默认值就按默认值直接跑。至少确认四项：

1. **跑批形式**：`--sut none` 核对标注（零成本）/ 回归集（`--regression-set`）/ 全量 / 只重判（`--re-evaluate`：scene 只补判口径已变的场次、会调裁判；perceive 整批重算，描述判分会重调裁判（`--no-describe` 关掉）；object 零模型调用整批重算；fdb 没有这个开关，判据代码或输入一变自动重算）。
2. **邀请口径**（仅 `scene`）：`autonomous` / `end_only` / `per_beat`，以及是否两种口径都跑作对照。
   建议按 [`docs/runbooks/scene.md`](docs/runbooks/scene.md)「邀请口径怎么选」的矩阵给出推荐，**但不要替用户决定**。
3. **被测系统范围**：单家 / `both`（前两家）/ `all`（五家串行）；`fdb` 只接受单家。
4. **是否多系统并行**：各家限流互不相干，可以按「任务 × 家」拆独立进程并行（`--sut` 给单家、`--name` 各不相同）；
   **MOSS 并发上限 = 1，它的几个任务必须串成一条链**。并行能显著缩短墙钟时间。

先做零成本的核对（`--sut none --limit 2`）是默认习惯，但它不能代替上面这四项确认——核对完仍要问。

## 评测口径的结论在这里

- 场景回复的邀请口径（`--window`）**选哪个、为什么、换了之后怎么读数**：
  [`docs/runbooks/scene.md`](docs/runbooks/scene.md)。**跑 `bench_cli.py scene` 之前先读它。**
- `--window` 的代码默认值是 `per_beat`，**默认值不等于推荐值**。正式批不要照抄默认值。
- 各评测线的设计口径以 `SKILL.md` / `capability.json` 为准；跑法见 `docs/runbooks/`。
- **要跑一整批（多 run / 多进程 / 要中断续跑）先读 [`docs/runbooks/common.md`](docs/runbooks/common.md)**：
  四项确认、环境预检、零成本核对、批次命名与续跑锚点、并行启动脚本、暂停恢复、读产物的正确字段。

## 其它硬约定（踩过的）

- **不做跨类平均**：FDB 不跨子集平均；场景回复不跨 task / 子类 / 厂家求总分。
- **场景线的沉默不是 0 分**（`rating: null`），例外是 `no_service_needed` 负例与 `preset_distractor`（干扰来人）：沉默记满分（规则分）。
- **别删 `001_cases/`**：fdb 的模型轨（`output.wav` / `run.json`）就在里面，删了不可重建；输入虽能从 `_case_store` 重新物化，但转换协议或 spec 变过就不再是同一份。
- **换 SUT 或改提示词要开新 run 目录**：续跑按会话指纹判定，配置一变会在原目录重跑并覆盖旧产物，旧结果就没了。
- 文档与代码冲突时**以代码与 `SKILL.md` / `capability.json` 为准**，并立即修正文档。
