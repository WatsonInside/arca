# 最高引擎级别压缩任务全局串行设计

- 日期：2026-12-08
- 范围：自适应压缩 Task 4
- 状态：方案 A 已获用户批准；本文档待复核；生产代码尚未修改
- 工作副本：`arca-adaptive-work`

## 1. 背景与问题

Arca 当前使用两个后台 worker，并以目标目录 bucket 限制冲突任务。不同 bucket 的压缩任务可以并行，包括多个实际运行于最高引擎级别的任务。

最高级别压缩可能同时消耗大量 CPU、内存和存储带宽。两个此类任务叠加时，可能让整台机器及 Arca 界面响应变差。仅限制单个进程的线程数不能限制多个任务叠加后的总资源压力。

本设计只调整任务调度，不修改压缩算法、引擎参数解析结果或单任务线程策略。

## 2. 已确认目标

1. 真正的最高引擎级别压缩任务在同一 Arca 进程内全局串行，即使它们属于不同 bucket。
2. 较轻任务继续使用现有两个 worker 并行，不被等待中的重任务堵在队列后面。
3. 重任务判定与实际引擎使用同一级别解析函数，避免 UI 档位、直接级别和实际参数不一致。
4. 保持现有目录隔离、排队取消、运行取消、异常收尾、shutdown 和 retry 语义。
5. 用确定性调度测试和真实 HTTP／引擎回归验证行为。

## 3. 非目标

- 不让所有压缩任务全局串行。
- 不改变 worker 数量、目录 bucket 规则或任务优先级接口。
- 不根据 CPU 型号、内存、温度或当前负载动态猜测重任务。
- 不修改 7-Zip、RAR、ZIP 或 zstd 的级别映射。
- 不在本任务中宣称已经消除真实 UI 卡顿；这需要后续真实界面测量。
- 不在本任务中打包、发布、推送、建 tag 或触发远端 CI。

## 4. 方案比较与决策

### 方案 A：现有条件变量加重任务占用标记（采用）

在 `JobManager` 现有的 `_cv` 临界区内维护 `_heavy_active: bool`。worker 选中并重任务即将启动时原子置位，任务完整结束后在同一临界区内复位并唤醒其他 worker。

优点：

- 复用现有队列锁和唤醒路径，改动范围最小。
- 能在同一个临界区完成“选择合格任务、取消复查、占用重任务资格、占用 bucket”。
- 不需要阻塞式 acquire，也不会引入新的取消等待点。
- 轻任务可以越过因 `_heavy_active` 暂不能启动的重任务。

代价：

- 必须严格保证所有读写都受 `_cv` 保护。
- 必须只在 worker 的现有 `finally` 中释放，避免许可重复释放或泄漏。

### 方案 B：全局 `Semaphore(1)`（不采用）

信号量可以表达唯一资格，但会在现有条件变量之外增加第二套同步机制。取消、shutdown、等待唤醒和释放所有权更难保持一致，尤其要避免 worker 等待信号量时无法及时响应状态变化。

### 方案 C：全局压缩互斥锁（不采用）

所有压缩任务都被迫串行，包括轻任务。它虽然简单，却违背“只有真正的最高级别任务串行，轻任务继续并行”的已确认范围。

## 5. 重任务判定

新增 `jobs.is_heavy_compress(opts: dict) -> bool`。输入为 `server._compress` 已校验并整理后的 `opts`，输出只表示该压缩任务是否需要全局串行。

### 5.1 同源解析

| 格式 | 解析方式 | 重任务条件 |
| --- | --- | --- |
| `7z` | `eng._level(level)` | 结果为 `9` |
| `zip` | `eng._level(level)` | 结果为 `9` |
| `rar` | `eng._level(level)` | 结果为 `9` |
| `tar.zst` | `zst.resolve_level(level)` | 结果为 `19` |

普通格式只接受 `eng.CREATE_FORMATS` 中除 `tar.zst` 外的已知创建格式；未知格式不进入普通格式分支。解析出现 `TypeError`、`ValueError`、`IndexError` 或 `OverflowError` 时返回 `False`，不因为无法确认而阻塞其他任务。

缺省 `level` 沿用压缩入口的默认值 `3`。空字典、未知任务种类和未标记的 `Job` 都不是重任务。

### 5.2 必须锁定的边界

| 输入 | 预期 |
| --- | --- |
| 7z 第 5 档 | 重任务 |
| 7z 第 4 档 | 轻任务 |
| ZIP 第 5 档 | 重任务 |
| RAR 第 5 档 | 重任务 |
| `tar.zst` 第 4 档 | 重任务，实际级别 19 |
| `tar.zst` 第 5 档 | 重任务，实际级别 19 |
| `tar.zst` 第 3 档 | 轻任务 |
| `tar.zst` 直接级别 6 | 轻任务 |
| `tar.zst` 直接级别 18 | 轻任务 |
| `tar.zst` 直接级别 19 | 重任务 |
| 7z 等级 `float("inf")` | 轻任务 |
| 7z 等级 `float("-inf")` | 轻任务 |
| 7z 等级 `float("nan")` | 轻任务 |
| `tar.zst` 等级 `float("inf")` | 轻任务 |
| `tar.zst` 等级 `float("-inf")` | 轻任务 |
| `tar.zst` 等级 `float("nan")` | 轻任务 |
| 空选项、未知格式或解析异常 | 轻任务 |

这里的关键是“实际最高级别”，而不是 UI 显示的第几档。zstd 第 4、5 档都映射到 19，因此两者必须同等处理。

## 6. 任务数据与创建路径

`Job.__slots__` 增加 `heavy`，默认值为 `False`，由 `extra.get("heavy", False)` 转为布尔值。

`server._compress` 在 `opts` 已整理完成后计算一次：

```python
heavy = jobs_mod.is_heavy_compress(opts)
```

创建 `Job("compress", ...)` 时传入该值。重任务标记属于调度元数据：

- 不需要暴露在 `Job.to_dict()` 的公共 UI 字段中。
- 不写入密码等敏感信息，也不改变现有安全参数字段。
- retry 已回到 `_compress` 入口，因此会重新从同一份规范化选项计算，不依赖可能缺字段的 `job.request`。
- 解压及其他任务种类保持默认 `False`。

## 7. 调度协议

### 7.1 状态与不变量

`JobManager.__init__` 增加：

```python
self._heavy_active = False
```

该字段表示“一个已取得重任务资格的 worker 尚未完成整个任务”，不表示队列里是否存在重任务。

不变量：

1. `_heavy_active` 只在 `_cv` 临界区内读写。
2. 任意时刻最多一个运行中的 `heavy=True` 任务。
3. `_heavy_active is True` 时，另一个 worker 不得选中新的重任务。
4. 重任务等待不妨碍其他 bucket 的轻任务被选中。
5. 现有 `_busy` bucket 规则仍然优先生效。
6. 取得重任务资格的 worker 必须在自己的 `finally` 中释放；其他路径不得代释放。

### 7.2 合格任务扫描

将当前“只按 bucket 选第一个任务”的逻辑改为在同一个 `_cv` 临界区内扫描第一个合格任务：

```python
jid = next((
    i for i in self._q
    if self._buckets[i] not in self._busy
    and not (self.jobs[i].heavy and self._heavy_active)
), None)
```

结果：

- 队列仍按原有顺序选择第一个可运行任务。
- 因重任务占用而暂不能运行的任务留在 `_q`，不会被移除或标为运行。
- 后续轻任务若 bucket 可用，可以被另一个 worker 选中。
- 没有合格任务时继续使用现有 `_cv.wait()`，不轮询、不忙等。

### 7.3 原子取得资格

worker 选中任务后，先执行现有的取消复查。只有任务仍未取消，才在同一个 `_cv` 临界区内执行：

```python
if job.heavy:
    self._heavy_active = True
self._busy.add(bucket)
```

由于合格任务扫描和该步骤处于同一临界区，不存在两个 worker 同时观察到 `_heavy_active is False` 后都启动重任务的窗口。

许可在 worker 中取得，不在 `submit()` 中预占。因此排队重任务不会阻止已运行轻任务，也不会因为排队取消而留下占用状态。

### 7.4 覆盖完整任务生命周期

资格从任务正式标记为运行之前开始，覆盖该 `job._task(job)` 的完整执行过程，包括：

- 输入扫描和准备；
- 引擎压缩；
- 覆盖压缩的校验与最终提交；
- 压缩任务附带的 PAR2 创建；
- 正常完成、失败或取消后的任务收尾。

不能在引擎子进程返回后立即提前释放，否则两个重任务仍可能在覆盖提交或 PAR2 阶段叠加。

## 8. 取消、异常与 shutdown

### 排队取消

排队任务即使带有 `heavy=True`，也没有取得资格。worker 选中后由现有取消复查终结它，不设置 `_heavy_active`。因此无需在 queued cancel 中增加释放逻辑。

### 运行取消

取消仍沿用现有任务取消和子进程收尾路径。只有任务进入 worker 现有 `finally` 后才释放资格，避免旧任务的收尾与新重任务重叠。

### 正常完成或异常

在现有 `finally` 的同一个 `_cv` 块中执行：

```python
if job.heavy:
    self._heavy_active = False
self._busy.remove(bucket)
self._cv.notify_all()
```

`_record()`、进程解绑及现有 pending 清理顺序不因本设计改变。无论任务成功、失败或取消，资格最终都必须释放。

### shutdown

不在 shutdown 中强行把 `_heavy_active` 清零。仍在运行的任务继续拥有自己的资格，直到现有 worker 收尾路径释放。queued shutdown 清理不改变运行任务的许可所有权。

## 9. 并发与性能影响

预期收益是避免两个最高级别压缩任务同时争用整机资源，并保留轻任务的并行响应能力。

明确代价：多个重任务的合计完成时间可能变长，因为它们不再并行。本设计优化的是峰值资源压力和可交互性，不是重任务总吞吐量。

完成实现后需要分别记录：

- 重任务是否严格串行；
- 轻任务是否仍能并行；
- 取消和异常后是否出现许可泄漏；
- 真实 UI 操作是否改善。

最后一项没有测量前只能标记为未验证，不能由调度测试直接推断。

## 10. 测试设计

### 10.1 判定单元测试

在 `scripts/resources_test.py` 覆盖第 5.2 节全部矩阵，并增加未知格式、缺省值和异常输入的 `False` 断言。

### 10.2 队列与真实 HTTP／引擎测试

在 `scripts/concurrency_test.py` 增加受控边界和真实入口测试：

1. 两个不同 bucket 的 7z 第 5 档任务不得同时越过受控 `engine.run` 完成边界。
2. 第二个重任务等待时，后续第 3 档轻任务必须能够运行。
3. 两个不同 bucket 的轻任务仍能并行，防止实现退化为全局压缩锁。
4. 排队重任务取消不占用资格。
5. 运行中的重任务取消后，第二个重任务能够启动。
6. 全部任务终结后 `_heavy_active is False` 且 `_busy` 为空。
7. 两个不同 bucket 的 `tar.zst` 第 4 档与第 5 档任务不得重叠。`tar.zst` 不经过 `engine.run`，而是直接调用 `zst.compress()`；必须为 `jobs.zst.compress` 单独建立受控边界，不能用 `engine.run` 的边界代替。该测试用于锁定两个 zstd 最高档位在调度层同样串行，而不只验证判定函数返回值。
8. 队列内部状态断言直接在 `_cv` 临界区内读取 `ctx.manager._heavy_active` 和 `_busy`，与现有测试直接读取 `_busy` 的方式一致；不得为了方便断言而把 `heavy` 加入 `Job.to_dict()` 或公共 API。

为让现有 `compress()` helper 接受格式覆盖，先构造默认 body，再执行 `body.update(extra)`，避免重复传递 `format` 关键字。

### 10.3 既有回归

实现后至少运行：

- `scripts/resources_test.py`
- `scripts/concurrency_test.py`
- `scripts/shutdown_test.py`
- `scripts/retry_plan_test.py`
- `scripts/jobwait_test.py`
- `make test-fast`

测试重点是既有轻任务并行、queued shutdown 清理、取消和 retry 行为保持不变。全量测试、打包和发布仍需按项目流程另行取得用户确认。

## 11. 实施边界

预计只修改：

- `src/arca/jobs.py`
- `src/arca/server.py`
- `scripts/resources_test.py`
- `scripts/concurrency_test.py`

采用测试先行：先加入判定和调度失败测试，确认当前实现暴露并行行为，再实现最小改动。不得顺带修改主副本、已安装 `/Applications/Arca.app`、版本号或发布资产。

## 12. 设计自审结论

- 串行范围与用户选择一致：仅实际最高级别，不阻塞轻任务并行。
- 判定与引擎使用同一解析函数，并明确 zstd 第 4／5 档及直接级别边界。
- 资格取得、取消复查和 bucket 占用位于同一 `_cv` 临界区。
- 资格覆盖完整任务，包含覆盖提交和 PAR2 阶段。
- 排队取消不占资格，运行取消及异常经现有 `finally` 释放。
- shutdown 和 retry 不新增第二套状态路径。
- 测试矩阵包含 7z 与 zstd 的调度层串行、轻任务跳过、轻任务并行、取消、收尾和既有回归；内部状态断言不扩张公共 API。
- 未把预期响应改善写成已经验证的性能结论。
