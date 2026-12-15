# 性能基准与 B4 判定（2026-10-26，2026-10-27 补 full 与长时 soak）

> 本文件只记录**实际跑过**的数据。没有同条件前后对比，因此不宣称任何性能提升。
> 原始 JSON 写入仓库 `build/`（`build/benchmark-*.json` / `build/benchmark-ui-*.json` /
> `build/soak-*.json`）。2026-10-26 那次外部磁盘脱机期间的历史归档保留在
> `.tmp/p1p3-logs/`；2026-10-27 返修已在原仓库 `build/` 正常复跑，下方 UI 数据即
> 本轮实际结果；2026-10-27 另补跑了 full 档与 30 分钟以上长时 soak。

## 怎么复现

```bash
build/venv/bin/python -S -E -B scripts/benchmark.py --mode quick
build/venv/bin/python -S -E -B scripts/benchmark.py --mode full
build/venv/bin/python -S -E -B scripts/benchmark_ui.py
build/venv/bin/python -S -E -B scripts/hotspot_profile.py --entries 50000
build/venv/bin/python -S -E -B scripts/hotspot_profile.py --entries 100000
```

- `quick`：1000 条 ZIP inspect、64 MiB 随机文件 7z 压缩+解压、2000 文件/200 目录扫描、4 路并发 inspect。
- `full`：同样的用例，512 MiB / 20000 文件 / 1000 目录 / 8 路并发。**不是** 1 GB 或 10 万文件的测试。
- `hotspot_profile.py`：独立的大规模合成语料压力分析，不改变上述 quick/full 基线；分别 profile ZIP inspect、legacy GBK ZIP plan、7z SLT 解析、覆盖条目剪枝与选中字节计算，语料生成不计入 profile 时间。
- 语料全部由固定脚本生成在 `build/`（`build/bench-*`、`build/bench-ui-*`，Chrome profile 在 `build/chrome-bench-*`；UI 基准的 HOME 用系统临时目录），跑完自动删除；不读取用户文件。
- 磁盘不足时脚本明确输出 `SKIPPED` 并退出 0，不会编造数字。
- 峰值内存取 `resource.getrusage(RUSAGE_SELF).ru_maxrss`（macOS 单位为字节），CPU 取 `time.process_time()`。
- 并发 inspect 先对固定合成的空 ZIP、Unicode 目录/文件名与损坏 ZIP 做顺序/并发回放，逐项比较返回值或异常类型与消息；结果写入 `cases.concurrent_inspect.replay`。不会录制真实用户调用或隐私数据。回放出现不一致时保存 JSON 并退出 1。
- 并发计时默认执行 7 轮，逐轮交换顺序/并发实现谁先运行；`seconds` 与 `cpu_seconds` 是中位数，`samples_seconds` 保留每轮原始墙钟样本。历史基线表保留当时的单次测量口径，不与新版中位数直接混比。
- 工具契约测试：`build/venv/bin/python -S -E -B scripts/benchmark_test.py` 和 `scripts/hotspot_profile_test.py`；分别纳入 `all_test.py --only benchmark` 与 `--only hotspot-profile`。

## 大规模热点专项（本机，2026-11-23）

环境为 macOS 27.3 / arm64 / 10 CPU / 16 GB / Python 3.13.12；两档均使用 1,000 个目录选择，数值为单次 cProfile 插桩测量，不作为性能提升或 CI 阈值。

| 操作 | 50,000 条目 | 100,000 条目 |
| --- | ---: | ---: |
| ZIP inspect | 0.3617 s（zipfile 快路径） | 2.2232 s（ZIP64 走 7zz，路径不同） |
| legacy GBK ZIP plan | 0.5047 s | 0.6640 s |
| 7z SLT 解析 | 0.2773 s | 0.4532 s |
| 覆盖条目剪枝 | 0.1158 s | 0.1327 s |
| 选中字节计算 | **4.9071 s** | **9.6447 s** |

优化前最明确的热点在 `server._selected_bytes`：100,000 条目、1,000 个目录选择时，内部前缀匹配生成器执行 50,150,000 次，墙钟 9.6447 s、主进程 CPU 9.2625 s。100,000 条目 ZIP 的 ZIP64 快路径回退也已被夹具覆盖，不能与 50,000 条目的 zipfile 数字直接作同路径扩展比较。

随后将选中字节计算改为“精确条目＋逐级祖先”的集合查找，避免每个归档条目扫描全部选择。50,000 条目、1,000 个目录选择、5 轮交错且无 cProfile 的 A/B 中，原实现中位数 0.8607 s，新实现 0.0103 s，speedup 83.56×；6 个固定语义回放全部一致，另有边界矩阵回归。该数字只代表此合成压力场景，不外推为整个应用的加速比。

## 基线（本机，2026-10-26）

- 机器：macOS 27.0.1 / arm64 / 10 CPU / 16 GB / Python 3.13.12
- 引擎：内置 7-Zip 26.05

### quick（`.tmp/p1p3-logs/benchmark-quick-final.json`）

| 用例 | 样本 | 耗时 | CPU | 峰值内存 |
| --- | --- | --- | --- | --- |
| ZIP inspect | 1000 条（返回 800 条，JSON 132,523 B，截断 200） | 0.005 s | 0.005 s | 33.0 MB |
| 7z 压缩 | 64 MiB 随机数据，`-mx1` | 1.921 s（产物 67,113,211 B，接近不可压） | 0.002 s | 100.3 MB |
| 7z 解压 | 64 MiB | 0.142 s | 0.003 s | 100.3 MB |
| 扫描 | 2000 文件 / 200 目录 / 128,000 B | 0.020 s | 0.017 s | 100.3 MB |
| 并发 inspect | 4 × 1000 条 ZIP | 串行 0.027 s / 并行 0.029 s（speedup 0.93） | — | — |

同条件重复跑（2026-10-26 17:06 与 17:22）的耗时在 0.005–0.012 s（inspect）、
1.9–3.3 s（64 MiB 压缩）之间波动，属于页缓存与机器负载差异；本轮只报告测量值，
不宣称任何"变快/变慢"。

注：压缩解的 CPU 时间远小于墙钟时间，说明 7zz 子进程的 CPU 没有计入本进程
`process_time`，这是预期行为；不要把它读成"压缩不耗 CPU"。

**并发结论**：4 个 1000 条 ZIP inspect 的串行与 4 线程几乎相同（0.93×）。这些小
归档的 inspect 是毫秒级 CPU/IO 混合任务，线程池收益被调度开销抵消；这次数据**不**
支持"并发 inspect 更快"的结论，也不作为 B1 并行任务队列的证据（那需要真实压缩/解压
任务与不同输出目录，未在本轮范围内）。

### full（本机，2026-10-27 实跑）

full 与 quick 是**不同数据规模**：两档数字不能直接读成"变快/变慢"。本轮只建立 full
基线，不宣称任何优化或回退。

- 命令：`build/venv/bin/python -S -E -B scripts/benchmark.py --mode full`
- 原始 JSON：`build/benchmark-full-20261027-045755.json`
- 完整日志：`build/benchmark-full-20261027-045755.log`
- 环境记录：`build/bench-env-full-20261027-045755.txt`
- 墙钟：2026-10-27 04:57:55 → 04:58:58（`/usr/bin/time` real 63.20 s，含语料生成与清理）
- 机器：macOS 27.0.1 / arm64（Apple T8132）/ 10 CPU / 16 GB / Python 3.13.12；
  内置 7-Zip 26.05；`build/`（外置 SSD）运行前后可用 252 GiB（脚本估算需 ~2.5 GB，
  未替换 build symlink，未迁移仓库）；运行前 load average ≈ 5.7（系统常驻负载，未清场）
- 数据规模（JSON `parameters` 实际值）：512 MiB、20,000 文件、1,000 目录、8 路并发
  inspect；JSON 无 `skipped` 字段，确认真实执行而非磁盘不足跳过

| 用例 | 样本 | 墙钟 | CPU（本进程） | 峰值内存 |
| --- | --- | --- | --- | --- |
| ZIP inspect | 1,000 条（返回 800，JSON 132,567 B，截断 200） | 0.0048 s | 0.0041 s | 30,146,560 B |
| 7z 压缩 | 512 MiB 随机数据，`-mx1` | 11.7453 s（产物 536,904,827 B，接近不可压） | 0.0024 s | 567,246,848 B |
| 7z 解压 | 512 MiB | 0.7466 s（输出 536,870,912 B，大小一致） | 0.0015 s | 567,246,848 B |
| 扫描 | 20,000 文件 / 1,000 目录 / 1,280,000 B | 0.2467 s | 0.1272 s | 567,246,848 B |
| 并发 inspect | 8 × 1,000 条 ZIP | 串行 0.0369 s / 并行 0.0434 s（speedup 0.85） | — | — |

口径与读法：

- 峰值内存是整个基准进程的 `ru_maxrss`，被"生成 512 MiB 随机缓冲"抬到约 541 MiB，
  **不是**应用解压 512 MiB 时的常驻内存；不要把它当应用内存基线。
- 压缩的 CPU 时间远小于墙钟，因为 7zz 子进程的 CPU 不计入本进程 `process_time`；
  不能读成"压缩不耗 CPU"（同 quick 段的说明）。
- 8 路并发 inspect 在本机没有收益（0.85×），与 quick 的 4 路（0.93×）方向一致：
  小归档 inspect 是毫秒级 CPU/IO 混合任务，线程池调度开销抵消收益。本轮不做并发优化。
- 测量期间未同时运行其他测试或 soak。

### 长时 soak（本机，2026-10-27 实跑，35 分钟）

- 命令：
  `build/venv/bin/python -S -E -B scripts/fuzz_soak_test.py --soak-seconds 2100 --heartbeat 30 --json build/soak-20261027-050205.json`
- 原始 JSON：`build/soak-20261027-050205.json`
- 心跳 JSONL：`build/soak-20261027-050205.json.heartbeats.jsonl`（64 次）
- 完整日志：`build/soak-20261027-050205.log`
- 环境记录：`build/soak-20261027-050205.env`
- 开始/结束：2026-10-27 05:02:08 → 05:37:09（实际 2100.3 s = **35.0 分钟**，
  requested 2100 s），连续运行、期间未跑其他测试
- 代码版本：HEAD `728df4b60f2edb4686093103cb0c8f0f2a425f8e` + 7 个未提交改动
  （soak 运行时工作树尚未提交；这 7 个文件是本轮改动，不含文档）；soak 开始后未再改产品代码
- 轮数：**512**；失败：**0**；未终结任务：0；心跳：**64 个采样点**（`--heartbeat 30`
  只是参数：脚本在每轮结束后判断是否输出，不是固定 30 秒整点）

| 场景 | 512 轮累计 |
| --- | --- |
| 压缩 + 整包解压（解压后逐文件 SHA256 闭环） | 512 次压缩 / 512 次解压 / 1,536 个文件哈希验证 |
| 部分解压（只选 1 项，校验未选项不落盘） | 512 |
| 取消 + 重试（fresh 回滚后重试至 done） | 512 取消 / 512 重试成功 / 81,920 个文件落盘校验 |
| 损坏 / 截断 / 垃圾 ZIP（4 变体）+ 路径穿越归档 | 2,560 次解压 + 2,048 次 inspect（口径见下） |
| 错误密码 + 正确密码 | 512 / 512 |
| 受控低磁盘（mock disk_usage，不写满真实磁盘） | 512 |
| 任务记录清理 | 每 20 轮 `clear_finished`，共 25 次；只清完成态，中断记录未出现 |
| journal / 临时文件清理 | 每轮断言 pending=0、本轮目录已删；最大临时树 34,015 B / 2 文件 |

> **inspect 计数口径**：2,048 次是按"512 轮 × 每轮 4 个损坏/截断/垃圾 ZIP 变体"推导的
> **执行次数**；最终 JSON 的 `scenario_counts` 只有 `bad_archive_extract`（=2,560，含路径
> 穿越），**没有**独立的 `bad_archive_inspect` 遥测字段。本文按脚本实际执行路径推导该
> 次数，未修改、也不声称原始 JSON/日志直接记录了它。

监控趋势（64 个心跳采样点；脚本在每轮结束后判断是否输出，间隔中位数 33.0 秒、最大 34.7 秒）：

- **RSS**：35.4–57.7 MB，峰值 60.9 MB，末次 41.4 MB；无随轮数单调增长的趋势。
- **文件描述符**：全程 6，无增长。
- **子进程**：心跳采样时 0；结束 drain 后 0（引擎子进程在单轮任务内启动并被回收，
  取消路径也会 terminate/wait）。心跳只能证明"没有跨轮累积"，不能排除任务运行瞬间的
  短暂子进程。
- **临时树 / HOME 状态**：全程 2 个文件 / 约 34 KB；`pending-jobs` journal 恒为 0，
  没有出现无界增长。
- **任务记录**：64 个心跳采样点观察到 `jobs_in_memory` 为 **10–200**，采样峰值为 **200**；
  脚本每 20 轮主动调用 `clear_finished`。200 只是本次采样到的峰值，**不是代码保证的
  硬上限**。history 受代码上限约束在 40 条——这是现有产品行为（任务页保留本次会话任务，
  用户可手动清理），不是泄漏；soak 内主动清理也验证了该路径可用。

边界：这是"同一进程内连续 512 轮重复场景 + 指标趋势"，不是真实用户长时间负载。只在
采样点观察 RSS/FD/子进程/临时文件；**没有**宣称"已证明不存在任何泄漏"，只能说本轮
未观察到增长，也未发现跨轮累积。

### UI 列表渲染（`build/benchmark-ui-20261027-001830.json`）

用真实 headless Chrome 加载当前源码构建的页面，打开 1000 条 ZIP（后端返回 800 条）。
下表是本轮实际复跑的结果（单次）：

| 阶段 | 结果 |
| --- | --- |
| 初始 200 行（含 `/api/inspect` 往返） | 45.9 ms |
| 点「显示全部」→ 800 行（layout + 两帧后的 paint） | 111.7 ms，6,400 个节点 |

低于 300 ms 交互预算，B4 判定不变。之前的 155.7 / 245.7 ms 是更早轮次的数据，
不再作为本轮结论引用。

### B4 判定（不改造，保留现状）

现有实现首屏固定渲染 200 行；800 行只在用户主动点「显示全部」时一次性渲染。
本轮实测 111.7 ms，低于仓库交互反馈预算（DESIGN.md §4：交互 ≤ 300 ms），且不发生在
默认浏览路径上。**因此本轮不引入分页/虚拟滚动**：收益未被数据证明，而改造会直接
触碰 A1 的选中状态、焦点保持与现有 `extract_list_test`/`menu_test` 断言。

后续触发条件（满足任一条再重做基准并考虑改造）：

1. 同机同命令 `expand_to_800` 的 `painted_ms` > 300 ms 连续两次；
2. 后端列表上限从 800 提高（例如 2,000+ 条），或首屏行数提高到 400+；
3. 真机/低配机走查出现可感知滚动卡顿，或 A1 的勾选操作在展开后出现掉帧。

---

## 环境事故说明（2026-10-26 17:10 前后）

执行本文件与最终门禁时，仓库 `build`（tracked symlink → `/Volumes/My PSSD/WorkBuddyCache/workspace-2026-10-21-build`）
所在外置 SSD 脱机且 `diskutil mount` 失败。`make test` 因此无法在原路径运行；
本轮在 `/tmp/arca-p1p3-run` 的**源码同哈希副本**（rsync 当前工作树，单独建 `build/`）
中完成两轮 24/24 门禁与基准，原始日志/JSON 已复制回 `.tmp/p1p3-logs/`。仓库 `build`
symlink 本身未被修改。外置盘恢复后建议在原路径复跑一次 `make test` 以消除副本变量。

## 仍未运行的项

- `full` 档、30 分钟以上 soak：2026-10-27 已实际运行，数据见上方 full 段与下方
  soak 段；此前"未运行"的历史记录不再适用。
- 覆盖率工具：本机未安装、本轮未运行；不提供百分比。若需复现，可自行安装
  `coverage` 后运行 `coverage run -m unittest discover scripts`，但这会引入开发期
  依赖，仓库默认不安装。
- 真实断电 / 磁盘写满 / 用户归档实验：不在本项目范围内，也不会作为基准运行。

---

## Task 6：最终大列表性能基准（冻结提交 `33837fb`，2026-12-10）

> 本段只记录**实际跑过**的最终样本。**每档只有一次最终样本**，因此不宣称统计稳定性、
> 不宣称普遍性能提升、也不宣称任何固定倍数改善。

### 采样窗口与执行顺序

- 最终采样窗口：**2026-12-10T02:50:54+0800 → 2026-12-10T02:51:14+0800**
  （`window.txt` 记录 `RERUN_START` / `RERUN_END`）
- 四条命令在同一个空闲窗口内**依次**执行，未并行其他测试；四条命令退出码均为 `0`。

```bash
scripts/benchmark_ui.py   --entries 50000
scripts/benchmark_ui.py   --entries 100000
scripts/hotspot_profile.py --entries 50000
scripts/hotspot_profile.py --entries 100000
```

各原始 JSON 记录的调用信息：

| JSON | 记录的调用信息 |
| --- | --- |
| `benchmark-ui-20261210-025100.json` | `command` = `scripts/benchmark_ui.py --entries 50000` |
| `benchmark-ui-20261210-025106.json` | `command` = `scripts/benchmark_ui.py --entries 100000` |
| `hotspot-profile-20261210-025107.json` | `parameters` = `{'entries': 50000, 'selection_count': 1000}` |
| `hotspot-profile-20261210-025109.json` | `parameters` = `{'entries': 100000, 'selection_count': 1000}` |

> hotspot JSON 不含 `command` 字段，上表填的是其 `parameters`（`entries` / `selection_count`）。

### 环境（只写原始证据可确认的项）

| 项 | 值 | 证据来源 |
| --- | --- | --- |
| 平台 | `macOS-27.3-arm64-arm-64bit-Mach-O` | hotspot JSON `machine.platform` |
| 架构 | `arm64` | `machine.machine` |
| Python | `3.13.12` | `machine.python` |
| CPU 数 | `10` | `machine.cpu_count` |
| 内存 | `17179869184` B | `machine.memory_bytes` |
| hotspot `selection_count` | `1000` | `parameters.selection_count` |
| Chrome 版本 | **原始证据未记录，本段不写** | — |
| 7zz 版本 | **原始证据未记录，本段不写** | — |

> 两份 UI JSON **不含** `machine` 字段；机器信息取自同一窗口内两份 hotspot JSON 的 `machine`。
> 两份 UI JSON 也**不含** HEAD 字段；采集前已核对工作树为冻结提交 `33837fb` 且 tracked 工作区干净。

### 原始 JSON 文件名

| 文件 | 内容 | `when` |
| --- | --- | --- |
| `benchmark-ui-20261210-025100.json` | UI 50000 | `2026-12-10T02:50:54+0800` |
| `benchmark-ui-20261210-025106.json` | UI 100000 | `2026-12-10T02:51:01+0800` |
| `hotspot-profile-20261210-025107.json` | hotspot 50000 | `2026-12-10T02:51:09+0800` |
| `hotspot-profile-20261210-025109.json` | hotspot 100000 | `2026-12-10T02:51:14+0800` |

对应的 pstats 目录：`hotspot-profile-20261210-025107.json.pstats/`、`hotspot-profile-20261210-025109.json.pstats/`。

### UI benchmark（两档完整指标）

| 指标 | `--entries 50000` | `--entries 100000` |
| --- | ---: | ---: |
| `sample.archive_entries` | 50001 | 100001 |
| `sample.requested_entries` | 50000 | 100000 |
| `initial_200.painted_ms` | 271.4 | 1003.2 |
| `initial_200.rows` | 200 | 200 |
| `initial_200.nodes` | 1810 | 1810 |
| `load_full.io_ms` | 545.4 | 199.4 |
| `load_full.ready_ms` | 608.2 | 236.5 |
| `load_full.rows` | 18 | 18 |
| `load_full.nodes` | 176 | 176 |
| `scroll_last.painted_ms` | 79.3 | 107.4 |
| `scroll_last.rows` | 17 | 17 |
| `scroll_last.nodes` | 167 | 167 |
| `scroll_last.last_path` | `group-099/deep/needle-last.txt` | `group-099/deep/needle-last.txt` |
| `filter_deep.painted_ms` | 233.0 | 245.1 |
| `filter_deep.rows` | 1 | 1 |
| `filter_deep.nodes` | 23 | 23 |
| `filter_deep.matched` | 1 | 1 |
| `filter_deep.filter_count` | `匹配 1 项 · 已选 1 项 · 筛选外仍选 50000 项` | `匹配 1 项 · 已选 1 项 · 筛选外仍选 100000 项` |
| `filter_deep.first_path` | `group-099/deep/needle-last.txt` | `group-099/deep/needle-last.txt` |
| `contract_ok` | `true` | `true` |
| `problems` | `[]` | `[]` |

`sample` 另记录 `initial_rows = 200`、`window_row_cap = 80`、`needle = group-099/deep/needle-last.txt`。

### hotspot_profile（两档）

| case | 50000 wall s | 50000 cpu s | 50000 计数 | 100000 wall s | 100000 cpu s | 100000 计数 |
| --- | ---: | ---: | --- | ---: | ---: | --- |
| `zip_inspect` | 0.3518 | 0.3508 | returned_entries=800，source_entries=50000 | 2.3059 | 2.2864 | returned_entries=800，source_entries=100000 |
| `legacy_zip_plan` | 0.3280 | 0.3272 | source_entries=50000，fixed_entries=50000 | 0.6760 | 0.6744 | source_entries=100000，fixed_entries=100000 |
| `slt_parse` | 0.2069 | 0.2060 | parsed_entries=50000 | 0.4045 | 0.4035 | parsed_entries=100000 |
| `prune_covered` | 0.0670 | 0.0667 | kept_entries=50000 | 0.1336 | 0.1334 | kept_entries=100000 |
| `selected_bytes` | 0.0530 | 0.0529 | selected_bytes=3200000 | 0.1060 | 0.1058 | selected_bytes=6400000 |

`parameters`：50000 档 `{"entries": 50000, "selection_count": 1000}`；100000 档 `{"entries": 100000, "selection_count": 1000}`。

`cleanup`：50000 档 `{"kept": false, "root": "removed"}`；100000 档 `{"kept": false, "root": "removed"}`（语料目录已删除）。

### 三类时间必须分开读

| 类别 | 字段 | 读法 |
| --- | --- | --- |
| **首屏绘制时间** | `initial_200.painted_ms` | 拖入归档 → 首屏 200 行绘制完成 |
| **完整加载 I/O 时间** | `load_full.io_ms` | 列举 I/O，**不是 paint 时间** |
| **完整加载就绪时间** | `load_full.ready_ms` | 含 I/O 的就绪时间，**不是 paint 时间** |
| **滚动交互绘制时间** | `scroll_last.painted_ms` | 滚到最后一个条目后的绘制 |
| **搜索交互绘制时间** | `filter_deep.painted_ms` | 输入 needle 后命中且统计为 1 项的绘制 |

`load_full` 按脚本口径**只报 `io_ms` / `ready_ms`，不报 `painted_ms`**；
**不得把 `load_full` 的 I/O 时间写成 paint 时间。**

### 300 ms 复跑规则与首屏时间

- 300 ms 复跑规则**只针对 `scroll_last` 与 `filter_deep`**。
- 本次两档的 `scroll_last` / `filter_deep` 均未超过 300 ms，**未触发复跑**，每档只有一次最终样本。
- **100000 档首屏 `initial_200.painted_ms` = 1003.2 ms，予以保留**；它不属于该 300 ms 规则的适用范围，
  也不据此触发复跑。
- **不得宣称所有交互均小于 300 ms。**

### 与 `0f4e411` 基线的算术差（两次单样本）

`0f4e411` 基线为 Task 5 合并之前的单次测量（`benchmark-ui-20261210-015225.json` / `benchmark-ui-20261210-015255.json`，`when` = `2026-12-10T01:52:19+0800` / `2026-12-10T01:52:50+0800`）。
下表 Δ **只是两次单样本的算术差**，不构成统计结论，不代表任何方向的稳定趋势。

| 指标 | 50000 基线 | 50000 最终 | Δ | 100000 基线 | 100000 最终 | Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `initial_200.painted_ms` | 333.2 | 271.4 | -61.8 | 1088.6 | 1003.2 | -85.4 |
| `initial_200.nodes` | 1609 | 1810 | +201 | 1609 | 1810 | +201 |
| `load_full.io_ms` | 566.1 | 545.4 | -20.7 | 229.2 | 199.4 | -29.8 |
| `load_full.ready_ms` | 638.5 | 608.2 | -30.3 | 234.3 | 236.5 | +2.2 |
| `load_full.nodes` | 157 | 176 | +19 | 157 | 176 | +19 |
| `scroll_last.painted_ms` | 82.1 | 79.3 | -2.8 | 113.9 | 107.4 | -6.5 |
| `scroll_last.nodes` | 149 | 167 | +18 | 149 | 167 | +18 |
| `filter_deep.painted_ms` | 232.8 | 233.0 | +0.2 | 263.3 | 245.1 | -18.2 |
| `filter_deep.nodes` | 21 | 23 | +2 | 21 | 23 | +2 |

行数（`rows`）在两次单样本中相同：首屏 200、`load_full` 18、`scroll_last` 17、`filter_deep` 1。

| hotspot case | 50000 基线 | 50000 最终 | Δ | 100000 基线 | 100000 最终 | Δ |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `zip_inspect` | 0.3649 | 0.3518 | -0.0132 | 2.2650 | 2.3059 | +0.0408 |
| `legacy_zip_plan` | 0.3348 | 0.3280 | -0.0067 | 0.7309 | 0.6760 | -0.0548 |
| `slt_parse` | 0.2071 | 0.2069 | -0.0002 | 0.4163 | 0.4045 | -0.0118 |
| `prune_covered` | 0.0663 | 0.0670 | +0.0006 | 0.1366 | 0.1336 | -0.0030 |
| `selected_bytes` | 0.0714 | 0.0530 | -0.0183 | 0.1154 | 0.1060 | -0.0094 |

DOM `nodes` 的差异与「每个数据行多一个压缩后大小列 `<td>`、表头多一个 `<th>`」这一结构变化一致：
首屏 +201（200 行 + 1 表头）、`load_full` +19（18 行 + 1 表头）、`scroll_last` +18（17 行 + 1 表头）、
`filter_deep` +2（1 行 + 1 表头）。这是**结构性差异**，不是性能指标。

### 最终 1000 档证据

**最终 1000 档已于 2026-12-10 03:13 补齐。**

- 在双方任务结束后的无干扰窗口，总协调于整合提交 `98b29d9` 单独执行
  `scripts/benchmark_ui.py --entries 1000`；产品源码与冻结提交 `33837fb` 相同，新增内容仅为测试和文档。
- 实际窗口：`2026-12-10T03:13:08+0800 → 2026-12-10T03:13:13+0800`，记录于
  `benchmark-1000-window.txt`；未并行其他测试或 benchmark。
- 原始 JSON：`.tmp/arca-task6-final-build/benchmark-ui-20261210-031313.json`。
- 使用新建隔离 venv、HOME／TMPDIR 和复制的已验证 `Arca-test.app` 启动器；这不是从零打包验证。
- 每档仍只有一次最终样本，本档同样不作统计稳定性或普遍提升结论。

| 指标 | `--entries 1000` |
| --- | ---: |
| `sample.archive_entries` | 1001 |
| `sample.requested_entries` | 1000 |
| `initial_200.painted_ms` | 130.3 |
| `initial_200.rows` / `nodes` | 200 / 1810 |
| `load_full.io_ms` / `ready_ms` | 35.7 / 142.2 |
| `load_full.rows` / `nodes` | 18 / 176 |
| `scroll_last.painted_ms` | 166.6 |
| `scroll_last.rows` / `nodes` | 17 / 167 |
| `scroll_last.last_path` | `group-099/deep/needle-last.txt` |
| `filter_deep.painted_ms` | 184.1 |
| `filter_deep.rows` / `nodes` | 1 / 23 |
| `filter_deep.matched` | 1 |
| `filter_deep.filter_count` | `匹配 1 项 · 已选 1 项 · 筛选外仍选 1000 项` |
| `filter_deep.first_path` | `group-099/deep/needle-last.txt` |
| `contract_ok` / `problems` | `true` / `[]` |

历史 `build/benchmark-ui-20261027-001830.json` 属于更早提交及 `arca-ui-render` 不同合同，
未用于上述结果。1000 档的 scroll／filter 均未超过 300 ms，未触发复跑。

### 已保留但未纳入本表的样本

- 2026-12-10 02:45 窗口曾采集过一组四档样本（`benchmark-ui-20261210-024539.json` / `-024545.json`、
  `hotspot-profile-20261210-024546.json` / `-024548.json` 及其 `.pstats` 目录）。
  该组样本**完整保留、未删除**，但**不纳入本段最终数值表**，也不作为结论依据。
- 50000／100000 及 hotspot 数值均来自 02:50:54–02:51:14 窗口的最终样本；1000 档数值来自上述 03:13:08–03:13:13 的独立补测窗口。
