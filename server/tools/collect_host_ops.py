#!/usr/bin/env python3
"""Collect host-level operational metrics into a read-only JSON snapshot.

Uses only the Python standard library so it can run directly under systemd
without granting shell or root privileges to the public API service.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import shutil
import socket
import ssl
import subprocess
import tempfile
import time


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def collect_cpu() -> dict:
    load_avg: list[float] | None = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg = [round(v, 2) for v in os.getloadavg()]
        except OSError:
            load_avg = None

    usage_pct: float | None = None
    proc_stat = pathlib.Path("/proc/stat")
    if proc_stat.is_file():
        def read_times():
            first = proc_stat.read_text(encoding="utf-8").splitlines()[0].split()
            if first[0] != "cpu":
                return None
            vals = [int(x) for x in first[1:]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return idle, sum(vals)

        try:
            t1 = read_times()
            time.sleep(0.2)
            t2 = read_times()
            if t1 and t2 and t2[1] > t1[1]:
                total_d = t2[1] - t1[1]
                idle_d = t2[0] - t1[0]
                usage_pct = round((1.0 - idle_d / total_d) * 100.0, 2)
        except (OSError, ValueError, IndexError):
            usage_pct = None

    return {
        "count": os.cpu_count(),
        "load_avg": load_avg,
        "usage_pct": usage_pct,
    }


def collect_memory() -> dict | None:
    meminfo = pathlib.Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    values: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) != 2:
                continue
            key = parts[0].strip()
            num_token = parts[1].strip().split()[0]
            values[key] = int(num_token) * 1024
    except (OSError, ValueError, IndexError):
        return None

    total = values.get("MemTotal", 0)
    avail = values.get("MemAvailable", values.get("MemFree", 0))
    if total <= 0:
        return None
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    swap_used_pct = round((swap_total - swap_free) / swap_total * 100.0, 2) if swap_total > 0 else 0.0
    return {
        "total_bytes": total,
        "available_bytes": avail,
        "used_pct": round((total - avail) / total * 100.0, 2),
        "swap_total_bytes": swap_total,
        "swap_used_pct": swap_used_pct,
    }


def collect_disks(paths: list[str]) -> list[dict]:
    items = []
    for p in paths:
        try:
            usage = shutil.disk_usage(p)
            used_pct = round((usage.total - usage.free) / usage.total * 100.0, 2) if usage.total else 0.0
            items.append(
                {
                    "path": p,
                    "total_bytes": usage.total,
                    "free_bytes": usage.free,
                    "used_pct": used_pct,
                }
            )
        except OSError as exc:
            items.append({"path": p, "error": type(exc).__name__})
    return items


def _systemctl_available() -> bool:
    return shutil.which("systemctl") is not None


def collect_services(units: list[str]) -> list[dict] | None:
    if not units or not _systemctl_available():
        return None
    results = []
    for unit in units:
        try:
            proc = subprocess.run(
                [
                    "systemctl",
                    "show",
                    unit,
                    "--property=ActiveState,SubState,NRestarts,ActiveEnterTimestamp",
                    "--no-pager",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            props = {}
            for line in proc.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
            n_restarts = None
            raw_restarts = props.get("NRestarts", "")
            if raw_restarts.isdigit():
                n_restarts = int(raw_restarts)
            results.append(
                {
                    "name": unit,
                    "active_state": props.get("ActiveState") or "unknown",
                    "sub_state": props.get("SubState") or "unknown",
                    "n_restarts": n_restarts,
                    "active_since": props.get("ActiveEnterTimestamp") or None,
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append({"name": unit, "active_state": "error", "error": type(exc).__name__})
    return results


def collect_timers(timers: list[str]) -> list[dict] | None:
    if not timers or not _systemctl_available():
        return None
    results = []
    for timer in timers:
        try:
            proc = subprocess.run(
                [
                    "systemctl",
                    "show",
                    timer,
                    "--property=ActiveState,LastTriggerUSec,NextElapseUSecRealtime",
                    "--no-pager",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            props = {}
            for line in proc.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
            results.append(
                {
                    "name": timer,
                    "active_state": props.get("ActiveState") or "unknown",
                    "last_trigger": props.get("LastTriggerUSec") or None,
                    "next_elapse": props.get("NextElapseUSecRealtime") or None,
                }
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append({"name": timer, "active_state": "error", "error": type(exc).__name__})
    return results


def collect_journal_error_counts(units: list[str]) -> dict | None:
    if not units or shutil.which("journalctl") is None:
        return None
    counts: dict[str, dict[str, int | None]] = {}
    for unit in units:
        entry: dict[str, int | None] = {}
        for label, since in (("last_1h", "1 hour ago"), ("last_24h", "24 hours ago")):
            try:
                proc = subprocess.run(
                    ["journalctl", "-u", unit, "-p", "err", "--since", since, "-o", "cat", "--no-pager"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if proc.returncode != 0:
                    entry[label] = None
                else:
                    lines = [ln for ln in proc.stdout.splitlines() if ln.strip() and not ln.startswith("-- ")]
                    entry[label] = len(lines)
            except (OSError, subprocess.SubprocessError):
                entry[label] = None
        counts[unit] = entry
    return counts


def collect_backup(backup_dir: str, max_age_hours: float, now_utc: dt.datetime | None = None) -> dict:
    if not backup_dir.strip():
        return {"configured": False, "stale": False}
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    root = pathlib.Path(backup_dir)
    if not root.is_dir():
        return {
            "configured": True,
            "stale": True,
            "max_age_hours": max_age_hours,
            "error": "backup_dir_not_found",
        }
    suffixes = (".dump", ".sql", ".sql.gz", ".tar.gz")
    candidates = []
    for path in root.rglob("*"):
        try:
            if path.is_file() and any(path.name.endswith(sfx) for sfx in suffixes):
                st = path.stat()
                candidates.append((st.st_mtime, st.st_size, path.name))
        except OSError:
            continue
    if not candidates:
        return {
            "configured": True,
            "stale": True,
            "max_age_hours": max_age_hours,
            "latest_file": None,
            "age_hours": None,
        }
    mtime, size, name = max(candidates, key=lambda item: item[0])
    mtime_dt = dt.datetime.fromtimestamp(mtime, tz=dt.timezone.utc)
    age_hours = round(max(0.0, (now - mtime_dt).total_seconds() / 3600.0), 2)
    return {
        "configured": True,
        "stale": age_hours > max_age_hours,
        "max_age_hours": max_age_hours,
        "latest_file": name,
        "latest_mtime": mtime_dt.isoformat(),
        "size_bytes": size,
        "age_hours": age_hours,
    }


def collect_tls_certs(hosts: list[str], now_utc: dt.datetime | None = None) -> list[dict] | None:
    if not hosts:
        return None
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    ctx = ssl.create_default_context()
    results = []
    for raw in hosts:
        host, _, port_str = raw.partition(":")
        host = host.strip()
        port = int(port_str) if port_str.strip().isdigit() else 443
        try:
            with socket.create_connection((host, port), timeout=5) as sock:
                with ctx.wrap_socket(sock, server_hostname=host) as tls:
                    cert = tls.getpeercert()
            not_after = cert.get("notAfter") if cert else None
            if not not_after:
                results.append({"host": raw, "error": "missing_not_after"})
                continue
            expires_at = dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), tz=dt.timezone.utc)
            days_remaining = round((expires_at - now).total_seconds() / 86400.0, 2)
            results.append(
                {
                    "host": raw,
                    "expires_at": expires_at.isoformat(),
                    "days_remaining": days_remaining,
                }
            )
        except (OSError, ssl.SSLError, ValueError) as exc:
            results.append({"host": raw, "error": type(exc).__name__})
    return results


def collect_snapshot(
    *,
    services: list[str],
    timers: list[str],
    journal_units: list[str],
    disk_paths: list[str],
    tls_hosts: list[str],
    backup_dir: str = "",
    backup_max_age_hours: float = 26.0,
) -> dict:
    now_utc = dt.datetime.now(dt.timezone.utc)
    return {
        "generated_at": now_utc.isoformat(),
        "hostname": socket.gethostname(),
        "cpu": collect_cpu(),
        "memory": collect_memory(),
        "disks": collect_disks(disk_paths),
        "services": collect_services(services),
        "timers": collect_timers(timers),
        "journal_errors": collect_journal_error_counts(journal_units),
        "backup": collect_backup(backup_dir, backup_max_age_hours, now_utc),
        "tls_certs": collect_tls_certs(tls_hosts, now_utc),
    }


def write_snapshot_atomic(output_path: pathlib.Path, data: dict) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ops-host-", suffix=".tmp", dir=str(output_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, output_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect host operational snapshot as read-only JSON.")
    parser.add_argument("--output", default="/var/lib/aizhuxue/ops-host-snapshot.json")
    parser.add_argument("--services", default="aizhuxue-api,aizhuxue-cms,caddy,postgresql")
    parser.add_argument("--timers", default="qiniu-cert-renew.timer")
    parser.add_argument("--journal-units", default="aizhuxue-api,aizhuxue-cms")
    parser.add_argument("--disk-paths", default="/")
    parser.add_argument("--tls-hosts", default="")
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--backup-max-age-hours", type=float, default=26.0)
    args = parser.parse_args(argv)

    snapshot = collect_snapshot(
        services=_parse_csv(args.services),
        timers=_parse_csv(args.timers),
        journal_units=_parse_csv(args.journal_units),
        disk_paths=_parse_csv(args.disk_paths),
        tls_hosts=_parse_csv(args.tls_hosts),
        backup_dir=args.backup_dir,
        backup_max_age_hours=args.backup_max_age_hours,
    )
    write_snapshot_atomic(pathlib.Path(args.output), snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
