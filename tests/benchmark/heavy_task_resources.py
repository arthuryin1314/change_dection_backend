"""Sample the #69 backend and host on the same clock as the browser and ASGI trace."""

import json
from os import getpid
from pathlib import Path
import sys
from time import sleep, time_ns

import psutil


def main():
    backend = psutil.Process(int(sys.argv[1]))
    psutil.cpu_percent()
    backend.cpu_percent()
    known_workers = {}
    while backend.is_running():
        disk = psutil.disk_io_counters()
        workers = {}
        worker_cpu, worker_memory = 0.0, 0
        for child in backend.children():
            try:
                if child.pid == getpid() or not child.name().lower().startswith("python"):
                    continue
                child = known_workers.get(child.pid, child)
                worker_cpu += child.cpu_percent()
                worker_memory += child.memory_info().rss
                workers[child.pid] = child
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        print(json.dumps({
            "sampleMs": time_ns() / 1_000_000,
            "hostCpuPercent": psutil.cpu_percent(),
            "logicalCpuCount": psutil.cpu_count(),
            "hostAvailableBytes": psutil.virtual_memory().available,
            "diskFreeBytes": psutil.disk_usage(str(Path.cwd().anchor)).free,
            "hostDiskBytesRead": disk.read_bytes,
            "hostDiskBytesWritten": disk.write_bytes,
            "backendCpuPercent": backend.cpu_percent(),
            "backendRssBytes": backend.memory_info().rss,
            "backendThreads": backend.num_threads(),
            "workerProcesses": len(workers),
            "workersCpuPercent": worker_cpu,
            "workersRssBytes": worker_memory,
        }), flush=True)
        known_workers = workers
        sleep(0.2)


if __name__ == "__main__":
    main()
