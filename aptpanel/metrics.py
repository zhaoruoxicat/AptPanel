"""Shared, in-memory snapshot of Linux resource usage."""
import os
from pathlib import Path
from threading import Lock
from time import monotonic

lock = Lock()
snapshot = None
previous = None
sample_time = 0.0
page_size = os.sysconf("SC_PAGE_SIZE")
ticks_per_second = os.sysconf("SC_CLK_TCK")


def sample():
    global snapshot, previous, sample_time
    with lock:
        now = monotonic()
        if snapshot is not None and now - sample_time < 1:
            return snapshot

        with Path("/proc/stat").open() as proc:
            cpu = [int(value) for value in proc.readline().split()[1:9]]
        total, idle = sum(cpu), sum(cpu[3:5])
        memory = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.split()[0]) * 1024
        disk = os.statvfs("/")
        used = disk.f_blocks - disk.f_bfree
        running = {}
        rss = []
        busy = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                data = (entry / "stat").read_text(errors="replace")
                start = data.index("(")
                end = data.rindex(")")
                fields = data[end + 2:].split()
                key = int(entry.name), int(fields[19])
                ticks = int(fields[11]) + int(fields[12])
                name = data[start + 1:end]
                item = {"pid": key[0], "name": name}
                running[key] = ticks
                rss.append(dict(item, value=max(0, int(fields[21])) * page_size))
                if previous and key in previous[2]:
                    delta = ticks - previous[2][key]
                    if delta > 0:
                        busy.append(dict(item, value=delta * 100 / ((now - sample_time) * ticks_per_second)))
            except (OSError, ValueError, IndexError):
                continue
        cpu_percent = None
        if previous and total > previous[0]:
            cpu_percent = 100 * (1 - (idle - previous[1]) / (total - previous[0]))
            cpu_percent = max(0, min(100, cpu_percent))
        snapshot = {
            "cpu": cpu_percent,
            "memory": 100 * (1 - memory["MemAvailable"] / memory["MemTotal"]),
            "disk": 100 * used / max(1, used + disk.f_bavail),
            "cpu_processes": sorted(busy, key=lambda item: -item["value"])[:5],
            "memory_processes": sorted(rss, key=lambda item: -item["value"])[:5],
        }
        previous = total, idle, running
        sample_time = now
        return snapshot
