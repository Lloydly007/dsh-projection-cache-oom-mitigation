#!/usr/bin/env python3
"""Reference bounded-chunk supervisor for DSH headless production.

The guard does not implement business logic and does not modify task databases.
It launches the official DSH CLI in one-shot headless mode with a fresh main
Session per chunk, bounds chunk lifetime, samples host memory/cache, runs
optional deterministic post commands, and archives the derived projection
cache so the next chunk starts from an empty cache.

Only <DSH_HOME>/storages/session_projcache/sessions is archived. Original
session logs, profiles, credentials and databases are never touched or read
for secrets. Defaults are conservative; use --cycles 1 --pause-on-exit first.
"""
from __future__ import annotations
import argparse, json, os, shutil, signal, subprocess, sys, threading, time, traceback
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil
except Exception:
    psutil = None

HERE = Path(__file__).resolve().parent
DEFAULT_PROBE = HERE / "host_probe.cjs"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{time.time_ns()}")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def cache_dir(dsh_home: Path) -> Path:
    return dsh_home / "storages" / "session_projcache" / "sessions"


def cache_stats(path: Path) -> dict:
    if not path.exists():
        return {"exists": False, "json_records": 0, "json_bytes": 0, "all_entries": 0, "all_bytes": 0, "gt_400k": 0}
    js, alls = [], []
    for p in path.iterdir():
        try:
            if p.is_file():
                n = p.stat().st_size
                alls.append(n)
                if p.name.endswith(".json"):
                    js.append(n)
        except OSError:
            pass
    return {"exists": True, "json_records": len(js), "json_bytes": sum(js), "all_entries": len(alls),
            "all_bytes": sum(alls), "gt_400k": sum(1 for n in js if n > 400_000)}


def archive_cache(dsh_home: Path, archive_root: Path, label: str) -> tuple[dict, dict | None]:
    """Move the derived cache directory to a timestamped archive; verify counts/bytes."""
    src = cache_dir(dsh_home)
    before = cache_stats(src)
    if not before["exists"] or before["all_entries"] == 0:
        return before, None
    archive_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = archive_root / f"{stamp}_{label}"
    i = 1
    while dest.exists():
        i += 1
        dest = archive_root / f"{stamp}_{label}_{i}"
    shutil.move(str(src), str(dest))
    after = cache_stats(dest)
    if any(after[k] != before[k] for k in ("json_records", "json_bytes", "all_entries", "all_bytes")):
        if not src.exists() and dest.exists():
            shutil.move(str(dest), str(src))
        raise RuntimeError("cache archive verification failed; cache moved back")
    src.mkdir(parents=True, exist_ok=True)
    manifest = {"at": now_iso(), "source": str(src), "archive": str(dest), "before": before, "after": after}
    atomic_json(dest.parent / (dest.name + ".manifest.json"), manifest)
    return before, manifest


def memory_status() -> dict:
    if psutil is None:
        return {}
    vm = psutil.virtual_memory()
    return {"total_phys_mb": round(vm.total / 1048576, 2), "avail_phys_mb": round(vm.available / 1048576, 2), "percent_used": vm.percent}


def process_memory(pid: int) -> tuple[dict | None, int]:
    if psutil is None:
        return None, 0
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            m = p.memory_info()
            root = {"rss_mb": round(getattr(m, "rss", 0) / 1048576, 2),
                    "private_mb": round(getattr(m, "private", getattr(m, "pagefile", 0)) / 1048576, 2),
                    "working_set_mb": round(getattr(m, "wset", getattr(m, "rss", 0)) / 1048576, 2)}
        children = []
        try:
            children = p.children(recursive=True)
        except Exception:
            pass
        tree_rss = root["rss_mb"]
        for c in children:
            try:
                tree_rss += c.memory_info().rss / 1048576
            except Exception:
                pass
        root["children_count"] = len(children)
        root["tree_rss_mb"] = round(tree_rss, 2)
        return root, len(children)
    except Exception:
        return None, 0


def kill_process_tree(pid: int) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)
        except Exception:
            pass
    elif psutil is not None:
        try:
            p = psutil.Process(pid)
            for c in p.children(recursive=True):
                try:
                    c.terminate()
                except Exception:
                    pass
            p.terminate()
        except Exception:
            pass


def recent_probe_row(path: Path) -> dict | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return json.loads(lines[-1]) if lines else None
    except Exception:
        return None


def summarize_probe(path: Path) -> dict:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    if not rows:
        return {"samples": 0}
    gc = [r for r in rows if r.get("forcedGc")]
    def mx(k, subset=rows): return max((r.get(k, 0) or 0 for r in subset), default=0)
    return {"samples": len(rows), "gc_samples": len(gc), "heap_limit_mb": rows[-1].get("heapSizeLimitMB"),
            "peak_rss_mb": mx("rssMB"), "peak_heap_used_mb": mx("heapUsedMB"), "peak_heap_total_mb": mx("heapTotalMB"),
            "last_heap_used_mb": rows[-1].get("heapUsedMB"),
            "post_gc_heap_used_last_mb": gc[-1].get("heapUsedMB") if gc else None,
            "post_gc_heap_used_max_mb": mx("heapUsedMB", gc)}


def lock_file(fd) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def unlock_file(fd) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass


def paused(pause_file: Path) -> dict | None:
    v = read_json(pause_file, None)
    return v if isinstance(v, dict) and v.get("paused") is True else None


def write_pause(pause_file: Path, reason: str, **extra) -> None:
    atomic_json(pause_file, {"paused": True, "reason": reason, "at": now_iso(), **extra})


def run_post_commands(commands: list[str], workspace: Path, env: dict, timeout: int) -> list[dict]:
    results = []
    for raw in commands:
        try:
            argv = json.loads(raw)
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
                raise ValueError("--post-command must be a JSON string array")
        except Exception as e:
            results.append({"argv": raw, "error": f"invalid JSON array: {e}", "exit_code": None})
            continue
        try:
            r = subprocess.run(argv, cwd=str(workspace), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            results.append({"argv": argv, "exit_code": r.returncode, "stdout_tail": r.stdout[-2000:], "stderr_tail": r.stderr[-2000:]})
        except Exception as e:
            results.append({"argv": argv, "error": f"{type(e).__name__}: {e}", "exit_code": None})
    return results


class Guard:
    def __init__(self, args):
        self.a = args
        self.state_dir = Path(args.state_dir).expanduser().resolve()
        self.log_dir = Path(args.log_dir).expanduser().resolve() if args.log_dir else self.state_dir / "logs"
        self.archive_root = Path(args.archive_root).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.pause_file = Path(args.pause_file).expanduser().resolve() if args.pause_file else self.state_dir / "production-pause.json"
        self.state_file = self.state_dir / "guard_state.json"
        self.events_file = self.log_dir / "events.jsonl"
        self.fd = None
        self.state = read_json(self.state_file, {"runs_total": 0, "consecutive_failures": 0, "runs": []})

    def event(self, **kwargs):
        with self.events_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now_iso(), **kwargs}, ensure_ascii=False) + "\n")

    def save_state(self):
        self.state["updated_at"] = now_iso()
        self.state["runs"] = self.state.get("runs", [])[-20:]
        self.state["paused"] = bool(paused(self.pause_file))
        atomic_json(self.state_file, self.state)

    def acquire(self):
        lock = self.state_dir / "guard.lock"
        self.fd = os.open(str(lock), os.O_CREAT | os.O_RDWR)
        try:
            lock_file(self.fd)
        except OSError:
            raise SystemExit("another guard owns the exclusive lock in this state-dir")
        os.ftruncate(self.fd, 0)
        os.write(self.fd, json.dumps({"pid": os.getpid(), "startedAt": now_iso()}).encode())

    def release(self):
        if self.fd is not None:
            unlock_file(self.fd)
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None

    def build_env(self, metrics_file: Path) -> dict:
        env = os.environ.copy()
        for k in ("DSH_SESSION_ID", "DSH_CHUNK_SESSION_ID", "DSH_CHUNK_ID"):
            env.pop(k, None)
        env["DSH_HOME"] = str(Path(self.a.dsh_home).expanduser().resolve())
        if self.a.runtime_user_home:
            env["USERPROFILE"] = str(Path(self.a.runtime_user_home).expanduser().resolve())
            env["HOME"] = str(Path(self.a.runtime_user_home).expanduser().resolve())
        env["DSH_TELEMETRY_DISABLED"] = "1"
        if self.a.dsh_exe:
            env["ELECTRON_RUN_AS_NODE"] = "1"
        probe = Path(self.a.metrics_probe).expanduser().resolve() if self.a.metrics_probe else DEFAULT_PROBE
        if probe.exists():
            extra = f'--require "{probe}" --expose-gc'
            env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "").strip() + " " + extra).strip()
            env["DSH_GUARD_METRICS_FILE"] = str(metrics_file)
        return env

    def launch_argv(self) -> list[str]:
        if self.a.dsh_exe:
            if not self.a.dsh_cli:
                raise ValueError("--dsh-cli is required together with --dsh-exe")
            return [str(Path(self.a.dsh_exe)), "--expose-internals", str(Path(self.a.dsh_cli).expanduser().resolve()),
                    "--profile", self.a.profile, "--json", "--permission-mode", self.a.permission_mode,
                    "--approval-policy", self.a.approval_policy, self.prompt]
        exe = self.a.dsh_cli or "dsh"
        return [exe, "--profile", self.a.profile, "--json", "--permission-mode", self.a.permission_mode,
                "--approval-policy", self.a.approval_policy, self.prompt]

    def run_cycle(self, index: int) -> dict:
        a = self.a
        t0 = time.time()
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        chunk_id = f"{stamp}-{a.label}-{index}"
        stdout_path = self.log_dir / f"{chunk_id}.stdout.jsonl"
        stderr_path = self.log_dir / f"{chunk_id}.stderr.log"
        samples_path = self.log_dir / f"{chunk_id}.samples.jsonl"
        probe_path = self.log_dir / f"{chunk_id}.v8.jsonl"
        run = {"chunk_id": chunk_id, "started_at": now_iso(), "status": "starting", "pid": None}
        dsh_home = Path(a.dsh_home).expanduser().resolve()
        workspace = Path(a.workspace).expanduser().resolve()

        before_cache, archived_before = archive_cache(dsh_home, self.archive_root, f"pre_{chunk_id}")
        run["cache_archived_before"] = archived_before
        run["cache_before"] = cache_stats(cache_dir(dsh_home))
        run["memory_before"] = memory_status()

        session_pointer = Path(a.chunk_pointer_file).expanduser().resolve() if a.chunk_pointer_file else None
        if session_pointer:
            atomic_json(session_pointer, {"active": True, "pending": True, "chunkId": chunk_id, "startedAt": now_iso()})
        if a.session_pointer_file:
            atomic_json(Path(a.session_pointer_file).expanduser().resolve(), {"sessionsRoot": str((dsh_home / "sessions").resolve()),
                        "dshHome": str(dsh_home), "owner": "dsh-headless-guard", "updatedAt": now_iso()})

        env = self.build_env(probe_path)
        argv = self.launch_argv()
        err_f = stderr_path.open("wb")
        proc = None
        session_id = None
        reader_error = None
        peak = {"host_working_set_mb": 0, "host_private_mb": 0, "tree_rss_mb": 0, "heap_used_mb": 0,
                "cache_json_records": 0, "cache_json_bytes": 0, "running": None}
        samples_f = samples_path.open("a", encoding="utf-8")
        try:
            proc = subprocess.Popen(argv, cwd=str(workspace), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err_f,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            run["pid"] = proc.pid
            run["status"] = "running"
            self.event(kind="chunk_started", chunk_id=chunk_id, pid=proc.pid, prompt_chars=len(self.prompt))

            def reader():
                nonlocal session_id, reader_error
                try:
                    with stdout_path.open("wb") as out_f:
                        assert proc.stdout is not None
                        for raw in iter(proc.stdout.readline, b""):
                            out_f.write(raw)
                            out_f.flush()
                            try:
                                ev = json.loads(raw.decode("utf-8", errors="replace"))
                                if ev.get("type") == "session" and ev.get("sessionId") and session_id is None:
                                    session_id = ev["sessionId"]
                                    if session_pointer:
                                        atomic_json(session_pointer, {"active": True, "pending": False, "chunkId": chunk_id,
                                                    "mainId": session_id, "cwd": ev.get("cwd"), "capturedAt": now_iso()})
                            except Exception:
                                pass
                except Exception as e:
                    reader_error = str(e)
            thread = threading.Thread(target=reader, daemon=True)
            thread.start()

            guard_written = False
            sample_count = 0
            while proc.poll() is None:
                elapsed = time.time() - t0
                pm, child_count = process_memory(proc.pid)
                sysmem = memory_status()
                cs = cache_stats(cache_dir(dsh_home))
                probe_row = recent_probe_row(probe_path)
                row = {"at": now_iso(), "elapsed_sec": round(elapsed, 2), "pid": proc.pid, "proc": pm,
                       "children_count": child_count, "os": sysmem, "cache": cs, "v8": probe_row}
                samples_f.write(json.dumps(row, ensure_ascii=False) + "\n"); samples_f.flush(); sample_count += 1
                if pm:
                    peak["host_working_set_mb"] = max(peak["host_working_set_mb"], pm.get("working_set_mb", 0))
                    peak["host_private_mb"] = max(peak["host_private_mb"], pm.get("private_mb", 0))
                    peak["tree_rss_mb"] = max(peak["tree_rss_mb"], pm.get("tree_rss_mb", 0))
                if probe_row:
                    peak["heap_used_mb"] = max(peak["heap_used_mb"], probe_row.get("heapUsedMB", 0) or 0)
                peak["cache_json_records"] = max(peak["cache_json_records"], cs["json_records"])
                peak["cache_json_bytes"] = max(peak["cache_json_bytes"], cs["json_bytes"])
                if not guard_written:
                    heap_used = (probe_row or {}).get("heapUsedMB", 0) or 0
                    ws = (pm or {}).get("working_set_mb", 0) or 0
                    if heap_used >= a.heap_guard_mb or ws >= a.ws_guard_mb:
                        guard_written = True
                        run["resource_guard_triggered"] = {"heap_used_mb": heap_used, "working_set_mb": ws}
                        write_pause(self.pause_file, "runtime_resource_guard", chunk_id=chunk_id, heap_used_mb=heap_used, working_set_mb=ws)
                        self.event(kind="resource_guard_triggered", chunk_id=chunk_id, heap_used_mb=heap_used, working_set_mb=ws)
                if elapsed > a.chunk_timeout_sec:
                    run["timeout_exceeded"] = True
                    self.event(kind="chunk_timeout", chunk_id=chunk_id, pid=proc.pid, elapsed_sec=elapsed)
                    kill_process_tree(proc.pid)
                    break
                time.sleep(a.poll_sec)
            rc = proc.wait()
            thread.join(timeout=15)
            run["exit_code"] = int(rc)
            run["ended_at"] = now_iso(); run["elapsed_sec"] = round(time.time() - t0, 2)
            run["peak"] = peak; run["samples"] = sample_count
        finally:
            samples_f.close(); err_f.close()
            if proc is not None and proc.poll() is None:
                kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=15)
                except Exception:
                    pass

        # Parse stdout again in case the reader missed an edge case.
        if session_id is None and stdout_path.exists():
            for line in stdout_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    ev = json.loads(line)
                    if ev.get("type") == "session" and ev.get("sessionId"):
                        session_id = ev["sessionId"]
                        break
                except Exception:
                    pass
        run["session_id"] = session_id
        run["stdout_path"] = str(stdout_path); run["stderr_path"] = str(stderr_path)
        run["samples_path"] = str(samples_path); run["probe_path"] = str(probe_path)
        run["probe_summary"] = summarize_probe(probe_path)
        run["cache_after"] = cache_stats(cache_dir(dsh_home))

        if session_pointer:
            atomic_json(session_pointer, {"active": False, "pending": False, "chunkId": chunk_id, "mainId": session_id,
                        "endedAt": now_iso()})

        post_env = env.copy()
        if session_id:
            post_env["DSH_CHUNK_SESSION_ID"] = session_id
        post_env["DSH_GUARD_CHUNK_ID"] = chunk_id
        run["post"] = run_post_commands(a.post_command, workspace, post_env, a.post_timeout_sec)

        archived_after = None
        try:
            _, archived_after = archive_cache(dsh_home, self.archive_root, f"post_{chunk_id}")
            run["cache_archived_after"] = archived_after
        except Exception as e:
            run["archive_after_error"] = f"{type(e).__name__}: {e}"
        run["cache_after_archive"] = cache_stats(cache_dir(dsh_home))
        run["memory_after"] = memory_status()

        problems = []
        if run.get("timeout_exceeded"):
            problems.append("timeout")
        if run.get("exit_code") != 0:
            problems.append(f"exit_code={run.get('exit_code')}")
        if not session_id:
            problems.append("no_session_id")
        for p in run["post"]:
            if p.get("exit_code") != 0:
                problems.append("post_command_failed")
                break
        if reader_error:
            problems.append("stdout_reader_error=" + reader_error)
        if run.get("archive_after_error"):
            problems.append("post_archive_error")
        run["problems"] = problems
        run["status"] = "ok" if not problems else "failed"
        runs_dir = self.log_dir / "runs"; runs_dir.mkdir(parents=True, exist_ok=True)
        atomic_json(runs_dir / f"{chunk_id}.json", run)
        self.event(kind="chunk_finished", **{k: run.get(k) for k in ("chunk_id", "status", "exit_code", "session_id", "elapsed_sec", "peak", "probe_summary", "problems")})
        return run

    def run(self) -> int:
        self.acquire()
        try:
            if paused(self.pause_file):
                self.event(kind="guard_blocked_by_pause", pause=paused(self.pause_file))
                print(json.dumps({"ok": False, "blocked": "paused", "pause": paused(self.pause_file)}, ensure_ascii=False))
                return 3
            self.event(kind="guard_start", pid=os.getpid(), args={k: v for k, v in vars(self.a).items() if k != "prompt"})
            results = []
            for i in range(1, self.a.cycles + 1):
                if paused(self.pause_file):
                    break
                try:
                    run = self.run_cycle(i)
                except Exception as e:
                    run = {"chunk_id": f"exception-{i}", "status": "failed", "error": f"{type(e).__name__}: {e}",
                           "traceback": traceback.format_exc()[-3000:], "problems": ["exception"]}
                    self.event(kind="cycle_exception", **run)
                results.append(run)
                self.state["runs_total"] = self.state.get("runs_total", 0) + 1
                self.state["last_run_id"] = run.get("chunk_id"); self.state["last_session_id"] = run.get("session_id")
                self.state["last_status"] = run.get("status")
                if run.get("status") == "ok":
                    self.state["consecutive_failures"] = 0
                else:
                    self.state["consecutive_failures"] = self.state.get("consecutive_failures", 0) + 1
                self.state["runs"] = (self.state.get("runs", []) + [{"chunk_id": run.get("chunk_id"), "status": run.get("status"),
                                     "at": run.get("ended_at"), "session_id": run.get("session_id"), "problems": run.get("problems")}])[-20:]
                self.save_state()
                if run.get("status") != "ok" and self.state["consecutive_failures"] >= self.a.max_failures:
                    write_pause(self.pause_file, "guard_failure_circuit_breaker", chunk_id=run.get("chunk_id"), problems=run.get("problems"))
                    self.event(kind="circuit_breaker", chunk_id=run.get("chunk_id"), problems=run.get("problems"))
                    break
                if run.get("status") != "ok":
                    time.sleep(min(60, 10 * self.state["consecutive_failures"]))
                if paused(self.pause_file):
                    break
            if self.a.pause_on_exit:
                write_pause(self.pause_file, "chunk_run_complete_awaiting_review", runs=len(results),
                            failed=sum(1 for r in results if r.get("status") != "ok"))
            self.save_state()
            ok = bool(results) and all(r.get("status") == "ok" for r in results) and len(results) == self.a.cycles
            print(json.dumps({"ok": ok, "cycles_requested": self.a.cycles, "cycles_completed": len(results),
                              "results": [{k: r.get(k) for k in ("chunk_id", "status", "exit_code", "session_id", "elapsed_sec", "problems", "peak", "probe_summary", "cache_after")} for r in results],
                              "paused": bool(paused(self.pause_file))}, ensure_ascii=False))
            return 0 if ok else 1
        finally:
            self.release()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsh-exe", help="Electron/DSH Desktop executable (runs with ELECTRON_RUN_AS_NODE=1). Omit to invoke --dsh-cli/dsh directly.")
    ap.add_argument("--dsh-cli", help="Path to @deepseek-ai/dsh/lib/bin.js when using --dsh-exe, or dsh CLI binary otherwise")
    ap.add_argument("--dsh-home", required=True, help="Isolated or shared DSH data directory")
    ap.add_argument("--runtime-user-home", help="Optional isolated user home (sets USERPROFILE and HOME for the child)")
    ap.add_argument("--workspace", required=True, help="Working directory for the headless run and post commands")
    ap.add_argument("--profile", default="headless")
    ap.add_argument("--permission-mode", default="danger-full-access")
    ap.add_argument("--approval-policy", default="never")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--prompt")
    src.add_argument("--prompt-file")
    ap.add_argument("--cycles", type=int, default=1)
    ap.add_argument("--chunk-timeout-sec", type=int, default=1800)
    ap.add_argument("--poll-sec", type=float, default=2.0)
    ap.add_argument("--archive-root", required=True, help="Directory for archived derivied session_projcache directories")
    ap.add_argument("--state-dir", required=True, help="Lock, state and default pause files")
    ap.add_argument("--log-dir", help="Events, stdout/stderr, samples and run summaries")
    ap.add_argument("--pause-file", help="Explicit pause gate path (default: <state-dir>/production-pause.json)")
    ap.add_argument("--pause-on-exit", action="store_true", help="Write a pause gate after this invocation finishes")
    ap.add_argument("--post-command", action="append", default=[], help="JSON string array; may be repeated; runs after each headless exit")
    ap.add_argument("--post-timeout-sec", type=int, default=300)
    ap.add_argument("--metrics-probe", help="Path to host_probe.cjs (default: sibling host_probe.cjs)")
    ap.add_argument("--session-pointer-file", help="Optional JSON file to publish {sessionsRoot,dshHome} for helper processes")
    ap.add_argument("--chunk-pointer-file", help="Optional JSON file to publish pending/mainId for drive/helper integration")
    ap.add_argument("--max-failures", type=int, default=2)
    ap.add_argument("--heap-guard-mb", type=float, default=1800.0)
    ap.add_argument("--ws-guard-mb", type=float, default=2500.0)
    ap.add_argument("--label", default="chunk")
    args = ap.parse_args()
    if args.prompt_file:
        args.prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    for name in ("dsh_home", "workspace"):
        if not Path(getattr(args, name)).expanduser().exists():
            ap.error(f"--{name.replace('_', '-')} does not exist: {getattr(args, name)}")
    sys.exit(Guard(args).run())


if __name__ == "__main__":
    main()
