"""Stream process and host resource samples for browser benchmarks."""

import argparse
import json
from pathlib import Path
from time import monotonic, sleep, time_ns

import psutil


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pid", type=int)
    parser.add_argument("--hot-cpu-percent", type=float, required=True)
    parser.add_argument("--exclude", type=int)
    args = parser.parse_args()
    root = psutil.Process(args.pid)
    excluded = psutil.Process(args.exclude) if args.exclude else None
    psutil.cpu_percent()
    previous_cpu: dict[tuple[int, float], float] = {}
    previous_tick = monotonic()
    while root.is_running():
        tick = monotonic()
        host = psutil.virtual_memory()
        skipped = set()
        if excluded is not None and excluded.is_running():
            skipped = {excluded.pid, *(child.pid for child in excluded.children(recursive=True))}
        active_cpu = {}
        chrome_rss = role_rss = process_count = 0
        chrome_cpu = role_cpu = 0.0
        hot_processes = {}
        for process in [root, *root.children(recursive=True)]:
            if process.pid in skipped:
                continue
            try:
                with process.oneshot():
                    key = (process.pid, process.create_time())
                    clock = process.cpu_times()
                    memory = process.memory_info().rss
                    browser = Path(process.name()).stem.lower() in {"chrome", "chromium", "msedge"}
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            total_cpu = clock.user + clock.system
            active_cpu[key] = total_cpu
            cpu = 0.0
            if key in previous_cpu:
                cpu = 100 * (total_cpu - previous_cpu[key]) / (tick - previous_tick)
            if cpu >= args.hot_cpu_percent:
                hot_processes[process.pid] = round(cpu, 1)
            role_cpu += cpu
            role_rss += memory
            process_count += 1
            if browser:
                chrome_cpu += cpu
                chrome_rss += memory
        print(json.dumps({
            "sampleMs": time_ns() / 1_000_000,
            "intervalMs": round(1000 * (tick - previous_tick), 1),
            "hostCpuPercent": psutil.cpu_percent(),
            "logicalCpuCount": psutil.cpu_count(),
            "hostAvailableBytes": host.available,
            "hostTotalBytes": host.total,
            "diskFreeBytes": psutil.disk_usage(Path.cwd().anchor).free,
            "roleProcessCount": process_count,
            "roleCpuPercent": round(role_cpu, 1),
            "roleRssBytes": role_rss,
            "chromeCpuPercent": round(chrome_cpu, 1),
            "chromeRssBytes": chrome_rss,
            "hotProcesses": hot_processes,
        }), flush=True)
        previous_cpu, previous_tick = active_cpu, tick
        sleep(max(0, 0.2 - (monotonic() - tick)))


if __name__ == "__main__":
    main()
