"""Reproducible before/after probes for adaptive compression.

The benchmark drives a fresh, windowed copy of Arca over its real HTTP API.
Only fixed synthetic inputs are used. Large products are deleted after each
scenario; raw measurements and failures are retained in JSON/JSONL.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import unittest
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
TASK_ROOT = ROOT.parent
CORPUS_SEED = 20261208
TERMINAL = {"done", "error", "cancelled"}
HTTP_INTERVAL = 0.25
RESOURCE_INTERVAL = 0.10
UI_NOMINAL_INTERVAL_MS = 50.0
SCENARIO_SPECS = (
    ("7z-max-single", "normal", ({"format": "7z", "level": 5},)),
    ("7z-max-double", "normal", ({"format": "7z", "level": 5},
                                  {"format": "7z", "level": 5})),
    ("zstd-level5-single", "normal", ({"format": "tar.zst", "level": 5},)),
    ("zstd-level5-double", "normal", ({"format": "tar.zst", "level": 5},
                                       {"format": "tar.zst", "level": 5})),
    ("zstd-level4-single", "normal", ({"format": "tar.zst", "level": 4},)),
    ("7z-heavy-plus-light", "normal", ({"format": "7z", "level": 5},
                                        {"format": "7z", "level": 3})),
    ("7z-manual-threads4", "normal", ({"format": "7z", "level": 5, "threads": 4},)),
    ("real-engine-cancellation", "cancel", ({"format": "7z", "level": 5},
                                             {"format": "tar.zst", "level": 5})),
)


def percentile(values, percent):
    """Return a linearly interpolated percentile, or None for no samples."""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * percent / 100.0
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def distribution(values):
    values = list(values or [])
    return {"count": len(values), "median": percentile(values, 50),
            "p95": percentile(values, 95),
            "max": max(values) if values else None,
            "min": min(values) if values else None}


def source_tree_hash(root: Path) -> str:
    """Hash relative paths and file contents in deterministic path order."""
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted((p for p in root.rglob("*") if p.is_file()),
                       key=lambda p: p.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(path.read_bytes())
    return digest.hexdigest()


def file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_corpus(root: Path, total_mib=128, seed=CORPUS_SEED):
    """Create a fixed half-compressible, half-random synthetic corpus."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    total_bytes = int(total_mib * 1024 * 1024)
    if total_bytes < 2:
        raise ValueError("corpus must contain at least two bytes")
    rng = random.Random(seed)
    file_count = 8
    sizes = [total_bytes // file_count] * file_count
    sizes[-1] += total_bytes - sum(sizes)
    files = []
    manifest = hashlib.sha256()
    compressible_bytes = 0
    random_bytes = 0
    for index, size in enumerate(sizes):
        kind = "compressible" if index % 2 == 0 else "random"
        if kind == "compressible":
            block = (f"Arca adaptive benchmark {seed} file {index}\n".encode("ascii")
                     + bytes(range(256)))
            data = (block * ((size + len(block) - 1) // len(block)))[:size]
            compressible_bytes += size
        else:
            data = rng.randbytes(size)
            random_bytes += size
        name = f"corpus-{index:02d}.bin"
        (root / name).write_bytes(data)
        file_hash = hashlib.sha256(data).hexdigest()
        files.append({"path": name, "bytes": size, "kind": kind, "sha256": file_hash})
        manifest.update(name.encode("ascii") + b"\0" + bytes.fromhex(file_hash))
    return {
        "seed": seed,
        "files": files,
        "fileCount": len(files),
        "totalBytes": total_bytes,
        "compressibleBytes": compressible_bytes,
        "randomBytes": random_bytes,
        "sha256": manifest.hexdigest(),
    }


def _parse_clock(value: str) -> float:
    parts = value.strip().split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours = "0"
        minutes, seconds = parts
    else:
        raise ValueError(f"unexpected ps time: {value!r}")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _parse_elapsed(value: str) -> float:
    days = 0
    if "-" in value:
        day_text, value = value.split("-", 1)
        days = int(day_text)
    parts = value.split(":")
    if len(parts) == 3:
        hours, minutes, seconds = parts
    elif len(parts) == 2:
        hours = "0"
        minutes, seconds = parts
    else:
        raise ValueError(f"unexpected ps elapsed time: {value!r}")
    return days * 86400 + int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def sample_pid(pid: int):
    """Sample one live PID; zombies and unavailable samples are not zeroes."""
    result = subprocess.run(
        ["ps", "-p", str(int(pid)), "-o", "pid=,rss=,time=,etime=,stat="],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    fields = result.stdout.strip().split()
    if len(fields) != 5 or fields[4].startswith("Z"):
        return None
    try:
        return {
            "pid": int(fields[0]),
            "rssBytes": int(fields[1]) * 1024,
            "cpuSeconds": _parse_clock(fields[2]),
            "elapsedSeconds": _parse_elapsed(fields[3]),
        }
    except (TypeError, ValueError):
        return None


def sanitized_argv(argv):
    """Keep switches and basenames while removing secrets and absolute paths."""
    clean = []
    for item in argv:
        text = str(item)
        if text.startswith(("-p", "-hp")) and len(text) > 2:
            clean.append(text[:2] + "<redacted>")
        elif os.path.isabs(text):
            clean.append("<path>/" + os.path.basename(text))
        else:
            clean.append(text)
    return clean


def completion_summary(samples):
    """Summarize samples without hiding skipped or failed measurements."""
    samples = list(samples)
    skipped = sum(sample.get("status") == "skipped" for sample in samples)
    failed = sum(sample.get("status") not in ("done", "skipped") for sample in samples)
    errors = [str(sample["error"]) for sample in samples
              if sample.get("status") != "done" and sample.get("error")]
    return {
        "complete": bool(samples) and not skipped and not failed and not errors,
        "total": len(samples),
        "done": sum(sample.get("status") == "done" for sample in samples),
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
    }


def parse_args(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if sum(arg == "--mode" for arg in argv) > 1:
        raise ValueError("before and after must be separate invocations")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--mode", choices=("before", "after"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--heartbeat-file")
    parser.add_argument("--json", dest="json_path")
    parser.add_argument("--corpus-mib", type=int, default=128)
    parser.add_argument("--app", default=str(TASK_ROOT / "adaptive-build" / "Arca-test.app"))
    args = parser.parse_args(argv)
    if args.self_test:
        return args
    if not args.mode or not args.json_path or not args.heartbeat_file:
        parser.error("--mode, --json and --heartbeat-file are required together")
    if args.rounds < 1 or args.corpus_mib < 1:
        parser.error("--rounds and --corpus-mib must be positive")
    if not os.path.isabs(args.heartbeat_file):
        parser.error("--heartbeat-file must be absolute")
    args.json_path = os.path.abspath(args.json_path)
    args.app = os.path.abspath(args.app)
    return args


def _self_test() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromName("adaptive_benchmark_test")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


class Api:
    def __init__(self, port, token):
        self.base = f"http://127.0.0.1:{port}/api"
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, path, body=None, timeout=10):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path, data=data,
            headers={"X-Arca-Token": self.token, "Content-Type": "application/json"})
        with self.opener.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def jobs(self):
        return {job["id"]: job for job in self.request("/jobs")["jobs"]}


class HttpProbe:
    def __init__(self, api):
        self.api = api
        self.samples = []
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="benchmark-http-probe")

    def _run(self):
        while not self.stopping.is_set():
            started = time.monotonic()
            row = {"wallTime": time.time(), "monotonicTime": started}
            try:
                self.api.request("/meta", timeout=1.0)
                row["rttMs"] = (time.monotonic() - started) * 1000
            except Exception as exc:  # timeouts and failures are evidence
                row["error"] = f"{type(exc).__name__}: {exc}"
                row["timedOut"] = isinstance(exc, TimeoutError)
            self.samples.append(row)
            self.stopping.wait(max(0, HTTP_INTERVAL - (time.monotonic() - started)))

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        rtts = [s["rttMs"] for s in self.samples if "rttMs" in s]
        return {
            "intervalSeconds": HTTP_INTERVAL,
            "samples": self.samples,
            "rttMs": distribution(rtts),
            "timeouts": sum(bool(s.get("timedOut")) for s in self.samples),
            "failures": sum("error" in s for s in self.samples),
        }


class ResourceProbe:
    """Poll real descendant 7zz/zstd PIDs without using RUSAGE_CHILDREN."""

    def __init__(self, root_pid):
        self.root_pid = int(root_pid)
        self.samples = []
        self.system = []
        self.processes = {}
        self.errors = []
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="benchmark-resource-probe")

    @staticmethod
    def _rows():
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss=,time=,etime=,stat=,comm="],
            text=True, capture_output=True, check=False, timeout=3)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "ps failed")
        rows = {}
        for line in result.stdout.splitlines():
            fields = line.strip().split(maxsplit=6)
            if len(fields) != 7:
                continue
            try:
                pid = int(fields[0])
                rows[pid] = {
                    "pid": pid, "ppid": int(fields[1]),
                    "rssBytes": int(fields[2]) * 1024,
                    "cpuSeconds": _parse_clock(fields[3]),
                    "elapsedSeconds": _parse_elapsed(fields[4]),
                    "stat": fields[5], "command": fields[6],
                }
            except (TypeError, ValueError):
                continue
        return rows

    def _descendant(self, row, rows):
        seen = set()
        pid = row["pid"]
        while pid in rows and pid not in seen:
            if pid == self.root_pid:
                return True
            seen.add(pid)
            pid = rows[pid]["ppid"]
        return False

    @staticmethod
    def _argv(pid):
        result = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                text=True, capture_output=True, check=False, timeout=3)
        if result.returncode != 0:
            return []
        try:
            return sanitized_argv(shlex.split(result.stdout.strip()))
        except ValueError:
            return ["<unparseable-command>"]

    def _poll(self):
        now = time.monotonic()
        wall = time.time()
        try:
            rows = self._rows()
        except Exception as exc:
            self.errors.append({"monotonicTime": now, "error": repr(exc)})
            return
        try:
            load = list(os.getloadavg())
        except OSError:
            load = None
        self.system.append({"wallTime": wall, "monotonicTime": now, "loadavg": load})
        live = set()
        for pid, row in rows.items():
            engine = os.path.basename(row["command"])
            if engine not in ("7zz", "zstd") or row["stat"].startswith("Z"):
                continue
            if not self._descendant(row, rows):
                continue
            live.add(pid)
            if pid not in self.processes:
                self.processes[pid] = {
                    "pid": pid, "engine": engine,
                    "firstWallTime": wall, "firstMonotonicTime": now,
                    "argv": self._argv(pid), "exitWallTime": None,
                    "exitMonotonicTime": None, "exitResolutionSeconds": RESOURCE_INTERVAL,
                }
            self.samples.append({"wallTime": wall, "monotonicTime": now, **row})
        for pid, process in self.processes.items():
            if pid not in live and process["exitMonotonicTime"] is None:
                process["exitWallTime"] = wall
                process["exitMonotonicTime"] = now

    def _run(self):
        while not self.stopping.is_set():
            started = time.monotonic()
            self._poll()
            self.stopping.wait(max(0, RESOURCE_INTERVAL - (time.monotonic() - started)))

    def start(self):
        self.thread.start()

    def engines_seen(self):
        return {p["engine"] for p in self.processes.values()
                if p["exitMonotonicTime"] is None}

    def stop(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        self._poll()
        by_pid = {}
        for pid, process in self.processes.items():
            samples = [s for s in self.samples if s["pid"] == pid]
            by_pid[str(pid)] = {
                **process,
                "sampleCount": len(samples),
                "cpuSecondsDelta": ((samples[-1]["cpuSeconds"] - samples[0]["cpuSeconds"])
                                    if len(samples) >= 2 else None),
                "maxRssBytes": max((s["rssBytes"] for s in samples), default=None),
                "lastElapsedSeconds": samples[-1]["elapsedSeconds"] if samples else None,
            }
        loads = [s["loadavg"][0] for s in self.system if s.get("loadavg")]
        return {
            "method": "descendant-pid-ps",
            "rootPid": self.root_pid,
            "intervalSeconds": RESOURCE_INTERVAL,
            "samples": self.samples,
            "systemSamples": self.system,
            "loadavg1": distribution(loads),
            "processes": by_pid,
            "errors": self.errors,
            "limitations": [
                "ps snapshots can miss short-lived processes and instantaneous RSS peaks",
                "CPU seconds are cumulative per PID; deltas are omitted when fewer than two samples exist",
                "exit timestamps are detection times bounded by the polling interval, not kernel exit timestamps",
            ],
        }


def memory_pressure():
    try:
        result = subprocess.run(["memorypressure"], text=True, capture_output=True,
                                check=False, timeout=4)
        matches = re.findall(r"System-wide memory free percentage:\s*(\d+)%", result.stdout)
        return {"available": bool(matches),
                "freePercent": int(matches[-1]) if matches else None,
                "exitCode": result.returncode,
                "error": result.stderr.strip() or None}
    except Exception as exc:
        return {"available": False, "freePercent": None, "error": repr(exc)}


def heartbeat_summary(path, start_wall, end_wall):
    """Attribute intervals by occurrence and briefly await the in-flight batch."""
    deadline = time.monotonic() + 1.5
    while True:
        rows = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        eligible = []
        excluded = 0
        selected_rows = 0
        errors = []
        for row in rows:
            intervals = row.get("intervalsMs", [])
            wall_times = row.get("intervalWallTimes", [])
            if isinstance(wall_times, list) and len(wall_times) == len(intervals):
                indices = [index for index, wall in enumerate(wall_times)
                           if isinstance(wall, (int, float)) and start_wall <= wall <= end_wall]
            elif start_wall <= float(row.get("wallTime", -1)) <= end_wall:
                indices = list(range(len(intervals)))
            else:
                indices = []
            if indices:
                selected_rows += 1
            for index in indices:
                interval = intervals[index]
                if not isinstance(interval, (int, float)) or interval < 0:
                    continue
                if row.get("visible") and row.get("keyWindow"):
                    eligible.append(interval)
                else:
                    excluded += 1
            if row.get("error") and start_wall <= float(row.get("wallTime", -1)) <= end_wall:
                errors.append(row["error"])
        if eligible or time.monotonic() >= deadline:
            return {
                "available": bool(eligible),
                "rawFile": str(path),
                "samplerIntervalSeconds": 1.0,
                "batchWaitLimitSeconds": 1.5,
                "pageIntervalMs": UI_NOMINAL_INTERVAL_MS,
                "attribution": "per-interval page wall time",
                "rows": selected_rows,
                "eligibleIntervals": len(eligible),
                "excludedNotVisibleOrKeyIntervals": excluded,
                "intervalMs": distribution(eligible),
                "driftMs": distribution([value - UI_NOMINAL_INTERVAL_MS for value in eligible]),
                "errors": errors,
                "scope": "real WKWebView page timer while the same app runs the benchmark jobs",
            }
        time.sleep(0.05)


def wait_for_heartbeat(path, timeout=40):
    deadline = time.monotonic() + timeout
    last_error = "heartbeat file has no samples"
    while time.monotonic() < deadline:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if row.get("error"):
                        last_error = row["error"]
                    if row.get("intervalsMs") and row.get("visible") and row.get("keyWindow"):
                        return True
        time.sleep(0.2)
    raise RuntimeError("real WKWebView heartbeat unavailable: " + str(last_error))


def submit_job(api, corpus_dir, output_dir, name, options):
    output_dir.mkdir(parents=True, exist_ok=True)
    body = {
        "inputs": [str(corpus_dir / item["path"]) for item in options["corpus"]["files"]],
        "destDir": str(output_dir), "name": name,
        "format": options["format"], "level": options["level"],
        "method": "auto", "solid": True, "splitBytes": 0,
        "excludeMeta": True, "encryptNames": True,
        "threads": options.get("threads", 0),
        "par2Percent": 0, "par2Single": False, "overwrite": False,
    }
    requested_wall = time.time()
    requested_mono = time.monotonic()
    response = api.request("/compress", body, timeout=30)
    return {"requestedWallTime": requested_wall, "requestedMonotonicTime": requested_mono,
            "response": response, "format": options["format"], "level": options["level"],
            "requestedThreads": options.get("threads", 0)}


def await_jobs(api, ids, timeout=900):
    deadline = time.monotonic() + timeout
    transitions = {jid: [] for jid in ids}
    previous = {}
    while time.monotonic() < deadline:
        states = api.jobs()
        for jid in ids:
            job = states.get(jid)
            if job is None:
                continue
            signature = (job["status"], job.get("phase"), job.get("started"), job.get("finished"))
            if previous.get(jid) != signature:
                transitions[jid].append({"wallTime": time.time(), "monotonicTime": time.monotonic(),
                                         "status": job["status"], "phase": job.get("phase"),
                                         "percent": job.get("percent")})
                previous[jid] = signature
        if all(states.get(jid, {}).get("status") in TERMINAL for jid in ids):
            return [states[jid] for jid in ids], transitions
        time.sleep(0.1)
    raise TimeoutError(f"jobs did not settle within {timeout}s: {ids}")


def cancel_and_reclaim(api, ids):
    states = api.jobs()
    for jid in ids:
        if states.get(jid, {}).get("status") not in TERMINAL:
            try:
                api.request("/job/cancel", {"id": jid})
            except Exception:
                pass
    try:
        await_jobs(api, ids, timeout=20)
    except Exception:
        pass


def job_evidence(jobs):
    evidence = []
    for job in jobs:
        started = job.get("started")
        finished = job.get("finished")
        created = job.get("created")
        evidence.append({
            "id": job["id"], "status": job["status"], "error": job.get("error"),
            "created": created, "started": started, "finished": finished,
            "queueSeconds": started - created if started and created else None,
            "runSeconds": finished - started if finished and started else None,
            "outputs": [os.path.basename(path) for path in job.get("outputs", [])],
            "result": job.get("result") or {},
        })
    overlaps = []
    for index, first in enumerate(jobs):
        for second in jobs[index + 1:]:
            if all(job.get("started") and job.get("finished") for job in (first, second)):
                seconds = min(first["finished"], second["finished"]) - max(first["started"], second["started"])
                overlaps.append({"jobs": [first["id"], second["id"]],
                                 "overlapSeconds": max(0.0, seconds),
                                 "overlapped": seconds > 0})
    return evidence, overlaps


def run_command(argv, timeout=300):
    started = time.monotonic()
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=timeout)
    record = {"argv": sanitized_argv(argv), "exitCode": result.returncode,
              "wallSeconds": time.monotonic() - started,
              "logTail": result.stdout.decode("utf-8", "replace")[-2000:]}
    if result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {record['logTail'][-500:]}")
    return record


def zstd_members(binary, archive):
    started = time.monotonic()
    proc = subprocess.Popen([binary, "-d", "-q", "-c", str(archive)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            names = [member.name for member in tf]
        proc.stdout.close()
        error = proc.stderr.read().decode("utf-8", "replace")
        code = proc.wait(timeout=30)
        if code:
            raise RuntimeError(f"zstd listing failed: {error[-500:]}")
        return {"memberCount": len(names), "members": names,
                "wallSeconds": time.monotonic() - started}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def zstd_extract(binary, archive, dest):
    started = time.monotonic()
    proc = subprocess.Popen([binary, "-d", "-q", "-c", str(archive)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
            tf.extractall(dest, filter="data")
        proc.stdout.close()
        error = proc.stderr.read().decode("utf-8", "replace")
        code = proc.wait(timeout=30)
        if code:
            raise RuntimeError(f"zstd extraction failed: {error[-500:]}")
        return {"wallSeconds": time.monotonic() - started}
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def validate_archive(archive, fmt, corpus, corpus_dir, engines, dest):
    dest.mkdir(parents=True, exist_ok=True)
    checks = {"create": {"exists": os.path.isfile(archive),
                         "outputBytes": os.path.getsize(archive)}}
    if not checks["create"]["exists"]:
        raise RuntimeError("archive missing after successful job")
    if fmt == "tar.zst":
        checks["list"] = zstd_members(engines["zstd"]["path"], archive)
        checks["integrity"] = run_command([engines["zstd"]["path"], "-q", "-t", archive])
        checks["extract"] = zstd_extract(engines["zstd"]["path"], archive, dest)
    else:
        checks["list"] = run_command([engines["7zz"]["path"], "l", archive])
        checks["integrity"] = run_command([engines["7zz"]["path"], "t", archive])
        checks["extract"] = run_command([
            engines["7zz"]["path"], "x", archive, "-o" + str(dest),
            "-aoa", "-bsp0", "-bso0", "-bse1", "-y",
        ])
    comparisons = []
    for item in corpus["files"]:
        extracted = dest / item["path"]
        actual = file_sha256(extracted) if extracted.is_file() else None
        comparisons.append({"path": item["path"], "expectedSha256": item["sha256"],
                            "actualSha256": actual, "match": actual == item["sha256"]})
    checks["contentSha256"] = comparisons
    if not all(item["match"] for item in comparisons):
        raise RuntimeError("extracted corpus SHA-256 mismatch")
    return checks


def execute_scenario(api, spec, round_index, corpus, corpus_dir, scenario_root,
                     heartbeat_file, engines, app_proc):
    name, kind, options = spec
    root = scenario_root / name
    root.mkdir(parents=True, exist_ok=True)
    resource = ResourceProbe(app_proc.pid)
    http = HttpProbe(api)
    sample = {"name": name, "round": round_index, "kind": kind, "status": "skipped",
              "startedWallTime": None, "finishedWallTime": None,
              "compressionWallSeconds": None, "error": None}
    ids = []
    start_mono = end_mono = None
    try:
        memory_before = memory_pressure()
        resource.start()
        http.start()
        start_mono = time.monotonic()
        sample["startedWallTime"] = time.time()
        submissions = []
        for index, option in enumerate(options):
            submission = submit_job(api, corpus_dir, root / f"output-{index}",
                                    f"{name}-r{round_index}-{index}",
                                    {**option, "corpus": corpus})
            submissions.append(submission)
            ids.append(submission["response"]["job"]["id"])
        sample["submissions"] = submissions
        cancel_records = {}
        if kind == "cancel":
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                states = api.jobs()
                seen = resource.engines_seen()
                for submission in submissions:
                    jid = submission["response"]["job"]["id"]
                    engine_name = "zstd" if submission["format"] == "tar.zst" else "7zz"
                    state = states.get(jid, {})
                    if jid not in cancel_records and engine_name in seen:
                        if state.get("status") in TERMINAL:
                            raise RuntimeError(f"{engine_name} finished before cancellation could be requested")
                        cancel_records[jid] = {"wallTime": time.time(),
                                               "monotonicTime": time.monotonic(),
                                               "engine": engine_name}
                        api.request("/job/cancel", {"id": jid})
                if len(cancel_records) == len(ids) and all(
                        states.get(jid, {}).get("status") in TERMINAL for jid in ids):
                    break
                time.sleep(0.03)
            else:
                raise TimeoutError("real engine cancellation scenario timed out")
            jobs, transitions = await_jobs(api, ids, timeout=30)
            sample["cancellationRequests"] = cancel_records
        else:
            jobs, transitions = await_jobs(api, ids)
        end_mono = time.monotonic()
        end_wall = time.time()
        sample["compressionWallSeconds"] = end_mono - start_mono
        sample["jobTransitions"] = transitions
        sample["jobs"], sample["overlaps"] = job_evidence(jobs)
        expected = "cancelled" if kind == "cancel" else "done"
        if any(job["status"] != expected for job in jobs):
            raise RuntimeError(f"unexpected terminal states: {[job['status'] for job in jobs]}")
    except Exception as exc:
        sample["status"] = "error"
        sample["error"] = str(exc)
        sample["traceback"] = traceback.format_exc()
        end_mono = time.monotonic()
        end_wall = time.time()
        if ids:
            cancel_and_reclaim(api, ids)
    finally:
        http_result = http.stop()
        resource_result = resource.stop()
        sample["http"] = http_result
        sample["resources"] = resource_result
        sample["memoryPressure"] = {"before": memory_before if 'memory_before' in locals() else None,
                                    "after": memory_pressure()}
        if start_mono is not None:
            sample["ui"] = heartbeat_summary(heartbeat_file, sample["startedWallTime"],
                                             end_wall)
        sample["finishedWallTime"] = time.time()

    if sample["status"] != "error":
        try:
            if kind == "normal":
                validation_started = time.monotonic()
                validations = []
                for submission in submissions:
                    validations.append(validate_archive(
                        submission["response"]["target"], submission["format"], corpus,
                        corpus_dir, engines, root / ("verify-" + submission["response"]["job"]["id"])))
                sample["validation"] = validations
                sample["validationWallSeconds"] = time.monotonic() - validation_started
                argv_rows = [p["argv"] for p in resource_result["processes"].values()]
                if name == "7z-manual-threads4" and not any("-mmt=4" in argv for argv in argv_rows):
                    raise RuntimeError("manual -mmt=4 was not observed in real 7zz argv")
                if name == "zstd-level4-single" and not any("-19" in argv for argv in argv_rows):
                    raise RuntimeError("zstd UI level 4 did not resolve to real -19")
                if name == "zstd-level5-single" and not any("-19" in argv for argv in argv_rows):
                    raise RuntimeError("zstd UI level 5 did not resolve to real -19")
            else:
                cancellations = []
                for submission in submissions:
                    jid = submission["response"]["job"]["id"]
                    request = cancel_records[jid]
                    job = next(job for job in jobs if job["id"] == jid)
                    exits = [p for p in resource_result["processes"].values()
                             if p["engine"] == request["engine"] and p["exitMonotonicTime"]]
                    first_exit = min((p["exitMonotonicTime"] for p in exits), default=None)
                    cancellations.append({
                        **request, "job": jid, "terminalStatus": job["status"],
                        "jobTerminalLatencySeconds": job["finished"] - request["wallTime"],
                        "processExitDetectedLatencySeconds": (first_exit - request["monotonicTime"]
                                                               if first_exit is not None else None),
                        "outputRemoved": not os.path.exists(submission["response"]["target"]),
                    })
                sample["cancellation"] = cancellations
                sample["outputCleanupComplete"] = all(row["outputRemoved"] for row in cancellations)
                if not sample["outputCleanupComplete"]:
                    sample.setdefault("warnings", []).append(
                        "cancelled output remained; preserved as product evidence, not a timing-channel failure")
            if not sample.get("ui", {}).get("available"):
                raise RuntimeError("no eligible visible/key real WKWebView heartbeat intervals")
            sample["status"] = "done"
            sample["error"] = None
        except Exception as exc:
            sample["status"] = "error"
            sample["error"] = str(exc)
            sample["traceback"] = traceback.format_exc()
    sample["largeArtifactsRemoved"] = False
    try:
        shutil.rmtree(root)
        sample["largeArtifactsRemoved"] = True
    except OSError as exc:
        sample["cleanupError"] = str(exc)
    return sample


def engine_identity(info, key, version_key):
    path = info[key]
    source_key = key[:-4] + "Source" if key.endswith("Path") else key + "Source"
    return {"path": path, "source": info.get(source_key),
            "version": info.get(version_key), "sha256": file_sha256(path) if path else None}


def git_source():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, text=True, capture_output=True,
                              check=True).stdout.strip()
    return {"sourceTreeSha256": source_tree_hash(ROOT / "src" / "arca"),
            "sourceHead": git("rev-parse", "HEAD"),
            "sourceStatus": git("status", "--porcelain")}


def prepare_app(template, run_root):
    destination = run_root / "Arca-benchmark.app"
    shutil.copytree(template, destination, symlinks=True)
    shutil.copy2(ROOT / "src" / "main.py", destination / "Contents" / "Resources" / "app" / "main.py")
    bundled_source = destination / "Contents" / "Resources" / "app" / "arca"
    shutil.rmtree(bundled_source)
    shutil.copytree(ROOT / "src" / "arca", bundled_source)
    bundled_vendor = destination / "Contents" / "Resources" / "app" / "vendor"
    for name in ("7zz", "zstd", "par2"):
        shutil.copy2(ROOT / "vendor" / name, bundled_vendor / name)
    bundled_hash = source_tree_hash(bundled_source)
    source_hash = source_tree_hash(ROOT / "src" / "arca")
    if bundled_hash != source_hash:
        raise RuntimeError("benchmark App source does not match worktree src/arca")
    signed = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(destination)],
                            text=True, capture_output=True, check=False, timeout=120)
    if signed.returncode != 0:
        raise RuntimeError("benchmark App ad-hoc resign failed: " + signed.stderr[-1000:])
    verified = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(destination)],
                              text=True, capture_output=True, check=False, timeout=60)
    if verified.returncode != 0:
        raise RuntimeError("benchmark App signature verification failed: " + verified.stderr[-1000:])
    return destination, {"path": str(destination), "sourceTreeSha256": bundled_hash,
                         "entryPointSha256": file_sha256(destination / "Contents" / "Resources" / "app" / "main.py"),
                         "matchesWorktreeSource": True, "adHocSignatureVerified": True}


def isolated_settings():
    state = Path(os.environ["ARCA_HOME"]) / "Library" / "Application Support" / "Arca"
    state.mkdir(parents=True, exist_ok=True)
    settings_path = state / "settings.json"
    existing = {}
    if settings_path.exists():
        existing = json.loads(settings_path.read_text(encoding="utf-8"))
    existing.update({"checkEngineUpdates": False, "checkAppUpdates": False,
                     "anonymousStats": False, "statsPrompted": True,
                     "suppressSound": True, "threads": 0})
    settings_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")


def stop_app(proc, heartbeat_file):
    result = {"requested": False, "cleanExit": False, "forced": False, "returnCode": None}
    if proc is None:
        return result
    stop_path = Path(heartbeat_file + ".stop")
    try:
        stop_path.touch()
        result["requested"] = True
        proc.wait(timeout=20)
        result["cleanExit"] = proc.returncode == 0
    except Exception:
        result["forced"] = True
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
    finally:
        try:
            stop_path.unlink()
        except OSError:
            pass
        result["returnCode"] = proc.poll()
    return result


def run_benchmark(args):
    if os.path.exists(args.json_path) or os.path.exists(args.heartbeat_file):
        raise RuntimeError("refusing to overwrite existing benchmark JSON or heartbeat JSONL")
    for name in ("HOME", "ARCA_HOME", "TMPDIR"):
        if not os.environ.get(name):
            raise RuntimeError(f"{name} must be explicitly isolated")
    run_root = TASK_ROOT / "adaptive-build" / f"benchmark-{args.mode}"
    if run_root.exists():
        shutil.rmtree(run_root)
    run_root.mkdir(parents=True)
    os.makedirs(args.json_path and os.path.dirname(args.json_path), exist_ok=True)
    os.makedirs(os.path.dirname(args.heartbeat_file), exist_ok=True)
    isolated_settings()
    report = {
        "schema": 1, "mode": args.mode, "roundsRequested": args.rounds,
        "startedWallTime": time.time(), "source": git_source(),
        "environment": {
            "platform": platform.platform(), "machine": platform.machine(),
            "python": sys.version, "cpuCount": os.cpu_count(),
            "diskFreeBytesAtStart": shutil.disk_usage(run_root).free,
            "httpIntervalSeconds": HTTP_INTERVAL,
            "resourceIntervalSeconds": RESOURCE_INTERVAL,
            "uiNominalIntervalMs": UI_NOMINAL_INTERVAL_MS,
            "home": os.environ["HOME"], "arcaHome": os.environ["ARCA_HOME"],
            "tmpdir": os.environ["TMPDIR"],
        },
        "scenarios": [], "skipped": [],
        "limitations": [
            "The task workspace filesystem had about 10 GiB free, so the default corpus is 128 MiB",
            "This is a local synthetic-corpus baseline, not a claim about every computer or workload",
            "HTTP and WKWebView responsiveness do not prove all other macOS applications remain responsive",
        ],
    }

    def save():
        report["completedWallTime"] = time.time()
        temporary = args.json_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, args.json_path)

    proc = None
    app_log = run_root / "app.log"
    try:
        corpus = make_corpus(run_root / "corpus", total_mib=args.corpus_mib)
        corpus["requestedMiB"] = args.corpus_mib
        report["corpus"] = corpus
        app_bundle, bundle_info = prepare_app(Path(args.app), run_root)
        report["appBundle"] = bundle_info
        save()
        port_file = run_root / "port.json"
        env = dict(os.environ)
        with open(app_log, "wb") as log:
            proc = subprocess.Popen([
                str(app_bundle / "Contents" / "MacOS" / "Arca"),
                "--port-file", str(port_file),
                "--heartbeat-file", args.heartbeat_file,
            ], cwd=run_root, env=env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 40
        while not port_file.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if not port_file.exists():
            raise RuntimeError(f"windowed benchmark App did not publish its port; log={app_log}")
        connection = json.loads(port_file.read_text(encoding="utf-8"))
        api = Api(connection["port"], connection["token"])
        meta = api.request("/meta", timeout=15)
        info = meta["engine"]
        engines = {
            "7zz": engine_identity(info, "enginePath", "engineVersion"),
            "zstd": engine_identity(info, "zstdPath", "zstdVersion"),
            "par2": engine_identity(info, "par2Path", "par2Version"),
        }
        if engines["7zz"]["version"] != "26.06":
            raise RuntimeError(f"unexpected measured 7zz version: {engines['7zz']}")
        if engines["zstd"]["version"] != "1.6.0" or engines["zstd"]["source"] != "user":
            raise RuntimeError(f"unexpected measured zstd identity: {engines['zstd']}")
        if engines["7zz"]["sha256"] != file_sha256(ROOT / "vendor" / "7zz"):
            raise RuntimeError("measured 7zz differs from worktree vendor/7zz")
        expected_zstd = Path(os.environ["ARCA_HOME"]) / "Library" / "Application Support" / "Arca" / "components" / "zstd"
        if engines["zstd"]["sha256"] != file_sha256(expected_zstd):
            raise RuntimeError("measured zstd differs from the fixed isolated 1.6.0 component")
        report["engines"] = engines
        report["appVersion"] = meta.get("version")
        wait_for_heartbeat(args.heartbeat_file)
        report["channels"] = {"realWkWebView": "available", "http": "available",
                              "perPidResources": "available"}
        save()
        stop_remaining = False
        for round_index in range(1, args.rounds + 1):
            for spec in SCENARIO_SPECS:
                if stop_remaining or proc.poll() is not None:
                    report["skipped"].append({"name": spec[0], "round": round_index,
                                              "status": "skipped",
                                              "error": "benchmark App stopped or real UI became unavailable"})
                    continue
                print(f"[{args.mode}] round {round_index}/{args.rounds}: {spec[0]}", flush=True)
                sample = execute_scenario(api, spec, round_index, corpus, run_root / "corpus",
                                          run_root / f"round-{round_index:02d}",
                                          args.heartbeat_file, engines, proc)
                report["scenarios"].append(sample)
                if sample["status"] == "error":
                    stop_remaining = True
                save()
    except Exception as exc:
        report["fatalError"] = str(exc)
        report["fatalTraceback"] = traceback.format_exc()
        completed = {(s["round"], s["name"]) for s in report["scenarios"]}
        skipped = {(s["round"], s["name"]) for s in report["skipped"]}
        for round_index in range(1, args.rounds + 1):
            for spec in SCENARIO_SPECS:
                if (round_index, spec[0]) not in completed | skipped:
                    report["skipped"].append({"name": spec[0], "round": round_index,
                                              "status": "skipped", "error": str(exc)})
    finally:
        report["appShutdown"] = stop_app(proc, args.heartbeat_file)
        if app_log.exists():
            shutil.copy2(app_log, os.path.splitext(args.json_path)[0] + "-app.log")
        entries = report["scenarios"] + report["skipped"]
        report["summary"] = completion_summary(entries)
        report["summary"]["expectedScenarios"] = args.rounds * len(SCENARIO_SPECS)
        report["summary"]["realUiMeasured"] = any(
            s.get("ui", {}).get("available") for s in report["scenarios"])
        report["summary"]["complete"] = bool(
            report["summary"]["complete"]
            and len(entries) == report["summary"]["expectedScenarios"]
            and report["summary"]["realUiMeasured"]
            and report["appShutdown"].get("cleanExit")
            and not report.get("fatalError"))
        save()
        if run_root.exists():
            shutil.rmtree(run_root)
    return report


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return _self_test()
    report = run_benchmark(args)
    print(json.dumps({"json": args.json_path, "summary": report["summary"],
                      "fatalError": report.get("fatalError")}, ensure_ascii=False, indent=2))
    return 0 if report["summary"]["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
