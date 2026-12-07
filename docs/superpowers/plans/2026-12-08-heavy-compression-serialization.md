# Heavy Compression Serialization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 Arca 中实际运行于最高引擎级别的压缩任务全局串行，同时保持轻任务双 worker 并行、目录隔离、取消、shutdown 和 retry 语义。

**Architecture:** 在 `server._compress` 用与引擎相同的级别解析函数计算内部 `Job.heavy` 标记；在 `JobManager` 现有 `_cv` 临界区内用 `_heavy_active: bool` 协调唯一重任务资格。worker 只扫描当前合格任务，因此后续轻任务可以越过等待中的重任务；资格覆盖完整任务并在现有 `finally` 中释放。

**Tech Stack:** Python 3、`threading.Condition`、`unittest`、`unittest.mock.patch`、Arca 本地 HTTP 服务、真实 7-Zip／zstd 引擎。

## Global Constraints

- 只在 `/Users/watsoninside/kimi/tasks/2026-11-23/14-27-30-d8b2fccf/arca-adaptive-work` 工作，不修改主副本或 `/Applications/Arca.app`。
- 已批准设计：`docs/superpowers/specs/2026-12-08-heavy-compression-serialization-design.md`，实现不得扩大其范围。
- 仅真正的最高引擎级别串行：7z／ZIP／RAR 解析级别 `9`，`tar.zst` 解析级别 `19`；轻任务继续双 worker 并行。
- `heavy` 是内部调度元数据，不加入 `Job.to_dict()`、HTTP API 或持久化重试参数。
- `_heavy_active` 只在 `_cv` 临界区内读写；只在 worker 取得资格和现有 `finally` 中改变，不新增 `Semaphore`、第二个条件变量或阻塞式 acquire。
- 资格覆盖扫描、压缩、覆盖提交、PAR2 和任务收尾；不在 submit、queued cancel 或 shutdown 中预占、释放或强行清零。
- 使用测试先行：先观察新测试在当前调度上的行为失败，再写最小实现；不得为迎合错误实现而放宽断言。
- 本地 commit 允许；未经用户另行明确确认，不 push、不建 tag、不触发远端 CI、不打包、不发布、不改版本号。
- 全量 `make test`、真实 UI 性能结论和发布留到后续用户确认；本计划的调度测试不能证明真实 UI 卡顿已经消失。

## File Map

- `src/arca/jobs.py`：重任务判定、`Job.heavy` 元数据、队列资格扫描及许可生命周期。
- `src/arca/server.py`：在规范化压缩选项后计算并传入 `heavy`。
- `scripts/resources_test.py`：级别矩阵、内部元数据和服务器标记单元测试。
- `scripts/concurrency_test.py`：真实 HTTP／引擎的 7z、zstd、轻任务、取消和状态收尾测试。
- 不创建新的生产模块，不修改前端、引擎级别映射、线程解析器或测试清单。

## Shell Setup

以下命令都从工作副本根目录执行：

```bash
cd /Users/watsoninside/kimi/tasks/2026-11-23/14-27-30-d8b2fccf/arca-adaptive-work
ROOT="$PWD"
mkdir -p "$ROOT/.tmp/adaptive-home" "$ROOT/.tmp/adaptive-tmp"
PY="$ROOT/build/venv/bin/python"
```

`build/venv/bin/python` 已存在。所有 Python 测试命令使用 `-S -E -B`，并通过 `HOME`、`ARCA_HOME`、`TMPDIR` 指向隔离目录。

---

### Task 1: 同源重任务判定与内部任务标记

**Files:**
- Modify: `scripts/resources_test.py`
- Modify: `src/arca/jobs.py:19-29`
- Modify: `src/arca/server.py:731-778`

**Interfaces:**
- Produces: `jobs.is_heavy_compress(opts: dict) -> bool`。
- Produces: `Job.heavy: bool`，缺省为 `False`。
- Consumes: `eng.CREATE_FORMATS`、`eng._level(level)`、`zst.resolve_level(level)`。
- Later tasks consume: `server._compress` 创建的压缩 `Job` 带有正确的内部 `heavy` 值。

- [ ] **Step 1: 写判定矩阵、内部字段和服务器标记失败测试**

在 `scripts/resources_test.py` 的 `CompressionResultTests` 前加入：

```python
class HeavyCompressionTests(unittest.TestCase):
    def test_only_actual_maximum_engine_levels_are_heavy(self):
        cases = [
            ({"format": "7z", "level": 5}, True),
            ({"format": "7z", "level": 4}, False),
            ({"format": "zip", "level": 5}, True),
            ({"format": "rar", "level": 5}, True),
            ({"format": "tar.zst", "level": 4}, True),
            ({"format": "tar.zst", "level": 5}, True),
            ({"format": "tar.zst", "level": 3}, False),
            ({"format": "tar.zst", "level": 6}, False),
            ({"format": "tar.zst", "level": 18}, False),
            ({"format": "tar.zst", "level": 19}, True),
            ({}, False),
            ({"format": "unknown", "level": 5}, False),
            ({"format": 7, "level": 5}, False),
            ({"format": "tar.zst", "level": "bad"}, False),
            ({"format": "tar.zst", "level": None}, False),
            ({"format": "7z", "level": float("inf")}, False),
            ({"format": "7z", "level": float("-inf")}, False),
            ({"format": "7z", "level": float("nan")}, False),
            ({"format": "tar.zst", "level": float("inf")}, False),
            ({"format": "tar.zst", "level": float("-inf")}, False),
            ({"format": "tar.zst", "level": float("nan")}, False),
        ]
        for opts, expected in cases:
            with self.subTest(opts=opts):
                self.assertEqual(jobs.is_heavy_compress(opts), expected)

    def test_job_heavy_is_internal_and_defaults_false(self):
        plain = jobs.Job("compress", "plain")
        heavy = jobs.Job("compress", "heavy", heavy=True)
        self.assertFalse(plain.heavy)
        self.assertTrue(heavy.heavy)
        self.assertNotIn("heavy", plain.to_dict())
        self.assertNotIn("heavy", heavy.to_dict())

    def test_server_marks_normalized_compression_job_heavy(self):
        with tempfile.TemporaryDirectory(prefix="arca-heavy-server-") as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("fixture", encoding="utf-8")
            manager = Mock(_cv=server.threading.Condition(), _targets={})
            handler = object.__new__(server.Handler)
            handler.ctx = SimpleNamespace(
                engine=SimpleNamespace(rar=True, zstd=True, par2=True),
                manager=manager)
            handler._err = lambda message: {"ok": False, "error": message}
            handler._json = lambda payload: payload
            result = handler._compress({
                "inputs": [str(source)], "format": "7z", "destDir": tmp,
                "name": "heavy", "level": 5})
            self.assertTrue(result["ok"])
            job = manager.submit.call_args.args[0]
            self.assertTrue(job.heavy)
            self.assertNotIn("heavy", result["job"])
```

- [ ] **Step 2: 运行新测试并确认当前实现失败**

Run:

```bash
env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/resources_test.py HeavyCompressionTests
```

Expected: FAIL。`jobs.is_heavy_compress` 尚不存在，服务器创建的 `Job` 也尚无 `heavy` 字段；这是测试要驱动的真实缺口。

- [ ] **Step 3: 实现同源判定和 `Job.heavy`**

在 `src/arca/jobs.py` 的 import 后、`class Job` 前加入：

```python
def is_heavy_compress(opts: dict) -> bool:
    """Only a positively identified maximum engine level is heavy."""
    try:
        fmt = opts.get("format") or ""
        if not isinstance(fmt, str):
            return False
        fmt = fmt.lower()
        level = opts.get("level", 3)
        if fmt == "tar.zst":
            return zst.resolve_level(level) == 19
        if fmt not in eng.CREATE_FORMATS:
            return False
        return eng._level(level) == 9
    except (TypeError, ValueError, IndexError, OverflowError):
        return False
```

在 `Job.__slots__` 的 `"_secrets"` 后增加 `"heavy"`，并在 `Job.__init__` 的 `_secrets` 赋值后增加：

```python
        self.heavy = bool(extra.get("heavy", False))
```

不要修改 `Job.to_dict()`。

- [ ] **Step 4: 在规范化选项后传入服务器标记**

在 `src/arca/server.py` 创建压缩 `Job` 的调用中增加一个关键字参数：

```python
            job = jobs_mod.Job("compress", label, subtitle=_join_inputs(inputs),
                               destPath=dest_dir, format=fmt.upper(), inputs=inputs,
                               planned=target, secrets=[pw],
                               heavy=jobs_mod.is_heavy_compress(opts),
                               request=jobs_mod.safe_request("compress", body))
```

判定必须读取当前 `opts`，不得改读 `body` 或 `job.request`。retry 已回到 `_compress`，无需新增 retry 分支。

- [ ] **Step 5: 运行单元回归并确认通过**

Run:

```bash
env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/resources_test.py
```

Expected: 退出码 0，零 failure／error；新矩阵、`Job` 默认值和服务器标记测试均执行。

- [ ] **Step 6: 提交 Task 1**

```bash
git add src/arca/jobs.py src/arca/server.py scripts/resources_test.py
git diff --cached --check
git commit -m "feat: classify maximum-level compression jobs"
```

---

### Task 2: 条件变量重任务许可与真实调度回归

**Files:**
- Modify: `scripts/concurrency_test.py:20-84`
- Modify: `src/arca/jobs.py:203-238,543-594`

**Interfaces:**
- Consumes: `jobs.is_heavy_compress()` 和 Task 1 写入的 `Job.heavy`。
- Produces: `JobManager._heavy_active: bool`，只在 `_cv` 临界区内读写。
- Preserves: `_q`、`_buckets`、`_busy`、双 worker、现有 cancel／shutdown／retry 接口。

- [ ] **Step 1: 调整测试 helper 并加入内部状态断言**

将 `scripts/concurrency_test.py` 的 import 改为：

```python
from arca import engine, jobs, server, util
```

将 `compress()` helper 改为先构造默认 body 再覆盖，避免重复 `format`：

```python
    def compress(self, directory, name="archive", **extra):
        dest = self.root / directory
        dest.mkdir(exist_ok=True)
        body = dict(inputs=[str(self.source)], destDir=str(dest),
                    name=name, format="zip")
        body.update(extra)
        return self.request("/compress", body)
```

在 `settled()` 后加入：

```python
    def assert_scheduler_drained(self):
        with self.ctx.manager._cv:
            self.assertFalse(self.ctx.manager._heavy_active)
            self.assertEqual(self.ctx.manager._busy, set())
```

不得把 `heavy` 加到 API 返回值来简化测试。

- [ ] **Step 2: 写 7z 串行、轻任务跳过和取消失败测试**

在 `ConcurrencyTests` 中加入以下三个测试：

```python
    def test_max_level_jobs_serialize_and_light_skips(self):
        first = self.compress("heavy-a", "first", format="7z", level=5)
        self.wait(lambda: len(self.completed) == 1)
        second = self.compress("heavy-b", "second", format="7z", level=5)
        light = self.compress("light", "light", format="7z", level=3)
        self.wait(lambda: len(self.completed) == 2)

        states = self.states()
        self.assertEqual(states[first["job"]["id"]]["status"], "running")
        self.assertEqual(states[second["job"]["id"]]["status"], "queued")
        self.assertEqual(states[light["job"]["id"]]["status"], "running")
        with self.ctx.manager._cv:
            self.assertTrue(self.ctx.manager._heavy_active)

        self.release.set()
        final = self.settled([first, second, light])
        self.assertTrue(all(j["status"] == "done" for j in final), final)
        self.assertGreaterEqual(final[1]["started"], final[0]["finished"])
        self.assert_scheduler_drained()

    def test_queued_heavy_cancel_does_not_acquire_permit(self):
        first = self.compress("queued-heavy", "first", format="7z", level=5)
        self.wait(lambda: len(self.completed) == 1)
        queued = self.compress("queued-heavy", "queued", format="7z", level=5)
        self.assertEqual(self.states()[queued["job"]["id"]]["status"], "queued")

        self.request("/job/cancel", {"id": queued["job"]["id"]})
        self.assertEqual(self.states()[queued["job"]["id"]]["status"], "cancelled")
        with self.ctx.manager._cv:
            self.assertTrue(self.ctx.manager._heavy_active)

        self.release.set()
        final = self.settled([first, queued])
        self.assertEqual([j["status"] for j in final], ["done", "cancelled"])
        self.assert_scheduler_drained()

    def test_running_heavy_cancel_releases_permit(self):
        first = self.compress("cancel-heavy-a", "first", format="7z", level=5)
        self.wait(lambda: len(self.completed) == 1)
        second = self.compress("cancel-heavy-b", "second", format="7z", level=5)
        self.assertEqual(self.states()[second["job"]["id"]]["status"], "queued")

        self.request("/job/cancel", {"id": first["job"]["id"]})
        self.release.set()
        final = self.settled([first, second])
        self.assertEqual([j["status"] for j in final], ["cancelled", "done"])
        self.assertGreaterEqual(final[1]["started"], final[0]["finished"])
        self.assert_scheduler_drained()
```

第一个测试验证跨 bucket 串行和轻任务跳过；第二个用同 bucket 保证排队取消场景独立成立；第三个验证运行取消后许可释放。既有 `test_distinct_buckets_fifo_skip_and_real_dom` 继续锁定轻任务并行，不得删改其并行断言。

- [ ] **Step 3: 写独立 zstd 受控边界和串行失败测试**

继续在 `ConcurrencyTests` 中加入：

```python
    def test_zstd_max_levels_serialize(self):
        original = jobs.zst.compress
        zstd_completed = []
        zstd_release = threading.Event()
        self.addCleanup(zstd_release.set)

        def controlled_zstd(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.lock:
                zstd_completed.append(kwargs["level"])
            if not zstd_release.wait(30):
                raise AssertionError("test zstd completion boundary timed out")
            return result

        with patch.object(jobs.zst, "compress", side_effect=controlled_zstd):
            first = self.compress("zstd-a", "first", format="tar.zst", level=4)
            self.wait(lambda: len(zstd_completed) == 1)
            second = self.compress("zstd-b", "second", format="tar.zst", level=5)
            light = self.compress("zstd-light", "light", format="7z", level=3)
            # New scheduler: the light 7z runs. Old scheduler: the second zstd
            # runs instead. Either signal proves the worker made its choice.
            self.wait(lambda: len(self.completed) == 1 or len(zstd_completed) == 2)
            states = self.states()
            self.assertEqual(states[first["job"]["id"]]["status"], "running")
            self.assertEqual(states[second["job"]["id"]]["status"], "queued")
            self.assertEqual(states[light["job"]["id"]]["status"], "running")
            with self.ctx.manager._cv:
                self.assertTrue(self.ctx.manager._heavy_active)

            zstd_release.set()
            self.release.set()
            final = self.settled([first, second, light])
            self.assertTrue(all(j["status"] == "done" for j in final), final)
            self.assertEqual(zstd_completed, [4, 5])
            self.assertGreaterEqual(final[1]["started"], final[0]["finished"])
            for response in (first, second):
                self.assertTrue(Path(response["target"]).is_file())
            self.assert_scheduler_drained()
```

这里必须调用原始 `jobs.zst.compress` 产生真实档案，再在等待边界记录级别；不能用 `engine.run` 代替。独立 `zstd_release` 的 cleanup 确保失败路径也能释放等待任务。

- [ ] **Step 4: 运行关键新测试并确认当前调度失败**

Run:

```bash
env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/concurrency_test.py \
  ConcurrencyTests.test_max_level_jobs_serialize_and_light_skips \
  ConcurrencyTests.test_zstd_max_levels_serialize
```

Expected: FAIL。当前两个重任务都能运行，因此第二个 7z 和第二个 zstd 任务不会保持 `queued`；不能用缺少 `_heavy_active` 的属性错误替代这一行为证据。

- [ ] **Step 5: 初始化唯一重任务状态**

在 `JobManager.__init__` 的 `_busy` 定义后加入：

```python
        self._heavy_active = False
```

该字段只能由 `_cv` 保护，不新增额外同步对象。

- [ ] **Step 6: 实现同临界区资格扫描和原子取得**

将 `_loop()` 中选择 `jid` 的一行替换为：

```python
                    jid = next((
                        i for i in self._q
                        if self._buckets[i] not in self._busy
                        and not (self.jobs[i].heavy and self._heavy_active)
                    ), None)
```

保留现有 `_q.remove(jid)`、取消复查和 bucket 读取。只在取消复查之后、现有 `_busy.add(bucket)` 前加入：

```python
                if job.heavy:
                    self._heavy_active = True
                self._busy.add(bucket)
```

不要在 `submit()` 中设置该字段。扫描、取消复查、重任务置位和 bucket 占用必须继续处于同一个 `with self._cv:` 块。

- [ ] **Step 7: 在现有 `finally` 中释放并唤醒**

在 `_loop()` 现有 `finally` 的最后一个 `with self._cv:` 块中，于 `_busy.remove(bucket)` 前加入：

```python
                        if job.heavy:
                            self._heavy_active = False
                        self._busy.remove(bucket)
```

保留后续 `_buckets.pop`、`_targets.pop` 和 `_cv.notify_all()`。不得在 queued cancel 或 shutdown 中添加对称清零逻辑。

- [ ] **Step 8: 运行完整并发套件并确认通过**

Run:

```bash
env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/concurrency_test.py
```

Expected: 退出码 0，`8 passed, 0 failed`。其中既有轻任务并行、取消回滚、唯一命名和 extract bucket 测试不得回退。

- [ ] **Step 9: 运行判定、取消、shutdown、retry 和快速门禁**

逐条运行，任何一条失败都先停止并定位，不继续提交：

```bash
env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/resources_test.py

env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/shutdown_test.py

env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/retry_plan_test.py

env HOME="$ROOT/.tmp/adaptive-home" ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" \
  "$PY" -S -E -B scripts/jobwait_test.py

env ARCA_HOME="$ROOT/.tmp/adaptive-home" TMPDIR="$ROOT/.tmp/adaptive-tmp" make test-fast
```

Expected: 每条命令退出码 0；shutdown 的 queued 清理、retry 预填和既有快速门禁保持通过。此处不声称全量 `make test` 或真实 UI 性能验证已经执行。

- [ ] **Step 10: 检查最终差异和内部接口边界**

Run:

```bash
git diff 6d0fa5d --check
git diff 6d0fa5d -- src/arca/jobs.py src/arca/server.py scripts/resources_test.py scripts/concurrency_test.py
```

核对：

- `heavy` 不出现在 `Job.to_dict()`。
- `_heavy_active` 的读取和写入均位于 `_cv` 内。
- 只有 worker 的取得点和现有 `finally` 会写 `_heavy_active`。
- 未新增 `Semaphore`、全局压缩锁、UI 字段、版本号或发布文件。
- zstd 测试使用独立 `jobs.zst.compress` 边界。

- [ ] **Step 11: 提交 Task 2**

```bash
git add src/arca/jobs.py scripts/concurrency_test.py
git diff --cached --check
git commit -m "fix: serialize maximum-level compression jobs"
git status --short
```

Expected: 提交只包含 Task 2 的调度实现和并发测试；`git status --short` 无未提交生产代码或测试变更。保留用户其他未相关文件，不做清理、回退或推送。

## Completion Evidence to Report

实施完成后只报告实际运行过的命令和结果，并明确：

1. 判定矩阵是否通过，包括 zstd 直接级别 6／18／19。
2. 7z 和 zstd 重任务是否都在调度层串行。
3. 轻任务跳过和既有轻任务并行是否通过。
4. 排队取消、运行取消、shutdown、retry 和快速门禁是否通过。
5. 是否留下未提交变更、未运行项目或测试警告。
6. 真实 UI 响应改善仍属未验证，除非另行完成真实界面测量。
