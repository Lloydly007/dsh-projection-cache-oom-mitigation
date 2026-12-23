#!/usr/bin/env python3
"""Safely archive the derived DSH session_projcache while no DSH process runs.

Default is dry-run. The authoritative session logs and all other DSH data are
never deleted or modified. An archive is reversible with --restore.

This tool intentionally works only on the derived cache directory:
  <DSH_HOME>/storages/session_projcache/sessions
"""
from __future__ import annotations
import argparse, json, os, shutil, sys, time
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil  # optional; used to refuse moving cache while DSH is alive
except Exception:
    psutil = None


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cache_paths(dsh_home: Path):
    parent = dsh_home / "storages" / "session_projcache"
    return parent, parent / "sessions"


def stats(path: Path) -> dict:
    if not path.exists():
        return {"exists": False, "json_records": 0, "json_bytes": 0, "all_entries": 0, "all_bytes": 0, "gt_400k": 0}
    all_sizes, json_sizes = [], []
    for p in path.iterdir():
        try:
            if p.is_file():
                n = p.stat().st_size
                all_sizes.append(n)
                if p.name.endswith(".json"):
                    json_sizes.append(n)
        except OSError:
            pass
    return {
        "exists": True,
        "json_records": len(json_sizes),
        "json_bytes": sum(json_sizes),
        "all_entries": len(all_sizes),
        "all_bytes": sum(all_sizes),
        "gt_400k": sum(1 for n in json_sizes if n > 400_000),
    }


def running_dsh_processes() -> list[dict]:
    """Best-effort guard. Only processes whose argv looks like the DSH host/CLI count."""
    if psutil is None:
        return []
    found = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmd = " ".join(p.info.get("cmdline") or []).replace("\\", "/")
            if "/lib/host.js" in cmd or "dsh/lib/bin.js" in cmd or "dsh-subprocess-local/lib/runner.js" in cmd:
                found.append({"pid": p.info.get("pid"), "name": p.info.get("name")})
        except Exception:
            pass
    return found


def archive(dsh_home: Path, archive_root: Path, execute: bool, ignore_process_check: bool = False):
    parent, cache = cache_paths(dsh_home)
    before = stats(cache)
    active = [] if ignore_process_check else running_dsh_processes()
    result = {
        "at": iso_now(), "mode": "execute" if execute else "dry-run",
        "dsh_home": str(dsh_home), "cache_dir": str(cache), "archive_root": str(archive_root),
        "before": before, "dsh_processes": active,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not execute:
        print("DRY RUN: no files were moved.", file=sys.stderr)
        return 0, None
    if not before["exists"] or before["all_entries"] == 0:
        print("Cache is empty or absent; nothing to archive.", file=sys.stderr)
        return 0, None
    if active:
        raise RuntimeError("DSH host/helper processes appear to be running; stop them before archiving. "
                           "This tool will not kill processes automatically.")
    archive_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = archive_root / f"session_projcache_{stamp}"
    i = 1
    while dest.exists():
        i += 1
        dest = archive_root / f"session_projcache_{stamp}_{i}"
    shutil.move(str(cache), str(dest))
    after = stats(dest)
    manifest = {"at": iso_now(), "source": str(cache), "archive": str(dest), "before": before, "after": after}
    if after["json_records"] != before["json_records"] or after["json_bytes"] != before["json_bytes"] or after["all_entries"] != before["all_entries"] or after["all_bytes"] != before["all_bytes"]:
        # Move back automatically if verification fails.
        if not cache.exists() and dest.exists():
            shutil.move(str(dest), str(cache))
        raise RuntimeError("Archive verification failed; the cache was moved back to its original path.")
    cache.mkdir(parents=True, exist_ok=True)
    manifest_file = dest.parent / (dest.name + ".manifest.json")
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "archive": str(dest), "manifest": str(manifest_file), "after": after}, ensure_ascii=False, indent=2))
    return 0, dest


def restore(dsh_home: Path, archive_dir: Path, execute: bool, ignore_process_check: bool = False):
    _, cache = cache_paths(dsh_home)
    src = archive_dir
    before = stats(src)
    print(json.dumps({"mode": "execute" if execute else "dry-run", "restore_from": str(src), "target": str(cache), "archive_stats": before}, ensure_ascii=False, indent=2))
    if not execute:
        print("DRY RUN: no files were moved.", file=sys.stderr)
        return 0
    if not src.exists():
        raise RuntimeError("Archive directory does not exist.")
    active = [] if ignore_process_check else running_dsh_processes()
    if active:
        raise RuntimeError(f"DSH processes are running: {active}; stop them before restoring cache.")
    if cache.exists() and any(cache.iterdir()):
        raise RuntimeError("Target cache directory is not empty; move it aside before restoring. Nothing was overwritten.")
    if cache.exists():
        cache.rmdir()
    shutil.move(str(src), str(cache))
    print(json.dumps({"ok": True, "restored_to": str(cache), "stats": stats(cache)}, ensure_ascii=False, indent=2))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dsh-home", required=True, help="DSH data directory (contains storages/ and sessions/)")
    ap.add_argument("--archive-root", required=False, help="Directory for timestamped projection-cache archives")
    ap.add_argument("--dry-run", action="store_true", help="Show what would happen without moving files (this is also the default without --execute)")
    ap.add_argument("--execute", action="store_true", help="Actually perform the move (default dry-run for both archive and restore)")
    ap.add_argument("--restore", metavar="ARCHIVE_DIR", help="Restore a previously archived session_projcache/sessions directory (use with --execute)")
    ap.add_argument("--ignore-process-check", action="store_true", help="Do not refuse merely because any DSH process is running. Use only when you have verified this cache belongs to a separate, stopped DSH home (for example an isolated headless home while a Desktop UI uses another home).")
    args = ap.parse_args()
    dsh_home = Path(args.dsh_home).expanduser().resolve()
    if args.restore:
        return restore(dsh_home, Path(args.restore).expanduser().resolve(), args.execute, args.ignore_process_check)
    if not args.archive_root:
        ap.error("--archive-root is required unless --restore is used")
    rc, _ = archive(dsh_home, Path(args.archive_root).expanduser().resolve(), args.execute, args.ignore_process_check)
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
