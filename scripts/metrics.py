"""Process-tree CPU and memory accounting with the benchmark shell excluded."""
from __future__ import annotations

from pathlib import Path
import threading
import time

# A short-lived process can exit between listing /proc and reading its files.
_VANISHED = (FileNotFoundError, ProcessLookupError, PermissionError, ValueError)


def parse_stat(text: str) -> tuple[int, int]:
    """Return (ppid, utime+stime ticks) from the contents of /proc/<pid>/stat."""
    end = text.rfind(")")
    fields = text[end + 2:].split()
    if len(fields) < 13:
        raise ValueError("invalid process stat")
    return int(fields[1]), int(fields[11]) + int(fields[12])


def snapshot(proc_root: str | Path = "/proc") -> dict[int, tuple[int, int]]:
    """Map pid -> (ppid, cpu ticks) for every visible process."""
    root = Path(proc_root)
    result = {}
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            result[int(entry.name)] = parse_stat((entry / "stat").read_text())
        except _VANISHED:
            continue
    return result


def descendants(processes: dict[int, tuple[int, int]], root_pid: int | None) -> set[int]:
    """Return root_pid and all of its descendants present in the snapshot."""
    if root_pid is None or root_pid not in processes:
        return set()
    children: dict[int, list[int]] = {}
    for pid, (parent, _) in processes.items():
        children.setdefault(parent, []).append(pid)
    result, stack = set(), [root_pid]
    while stack:
        pid = stack.pop()
        if pid in result:
            continue
        result.add(pid)
        stack.extend(children.get(pid, ()))
    return result


def editor_pids(processes: dict[int, tuple[int, int]], root_pid: int, shell_pid: int | None) -> set[int]:
    """Editor process tree minus the benchmark shell and everything it runs."""
    return descendants(processes, root_pid) - descendants(processes, shell_pid)


def read_pss_kib(pid: int, proc_root: str | Path = "/proc") -> int | None:
    try:
        for line in (Path(proc_root) / str(pid) / "smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1])
    except _VANISHED:
        return None
    return None


class CpuAccumulator:
    """Accumulate CPU ticks of a changing set of processes across snapshots.

    Processes already present in the first snapshot contribute only deltas.
    Processes first seen later were born during the measurement, so their
    whole counter is attributed to it.
    """

    def __init__(self) -> None:
        self.previous: dict[int, int] = {}
        self.started = False
        self.total_ticks = 0

    def add(self, processes: dict[int, tuple[int, int]], pids: set[int]) -> int:
        current = {pid: processes[pid][1] for pid in pids if pid in processes}
        for pid, ticks in current.items():
            if pid in self.previous:
                delta = ticks - self.previous[pid]
                if delta < 0:
                    raise ValueError("process CPU counter moved backwards")
                self.total_ticks += delta
            elif self.started:
                self.total_ticks += ticks
        self.previous = current
        self.started = True
        return self.total_ticks


class TreeSampler(threading.Thread):
    """Sample editor CPU (every interval) and PSS (every pss_every samples)."""

    def __init__(self, root_pid: int, interval: float = 0.1, pss_every: int = 5,
                 proc_root: str | Path = "/proc") -> None:
        super().__init__(daemon=True)
        self.root_pid = root_pid
        self.shell_pid: int | None = None
        self.interval = interval
        self.pss_every = pss_every
        self.proc_root = proc_root
        self.lock = threading.Lock()
        # (wall time, cumulative ticks)
        self.cpu: list[tuple[float, int]] = []
        # (wall time, total PSS KiB)
        self.pss: list[tuple[float, int]] = []
        self.error: str | None = None
        self._stop = threading.Event()
        self._accumulator = CpuAccumulator()

    def run(self) -> None:
        index = 0
        try:
            while not self._stop.is_set():
                processes = snapshot(self.proc_root)
                if self.root_pid not in processes:
                    raise ValueError("editor root process disappeared")
                pids = editor_pids(processes, self.root_pid, self.shell_pid)
                now = time.time()
                ticks = self._accumulator.add(processes, pids)
                pss = None
                if index % self.pss_every == 0:
                    values = [read_pss_kib(pid, self.proc_root) for pid in pids]
                    pss = sum(value for value in values if value is not None)
                with self.lock:
                    self.cpu.append((now, ticks))
                    if pss is not None:
                        self.pss.append((now, pss))
                index += 1
                self._stop.wait(self.interval)
        except Exception as error:  # surfaced by the trial as an invalid result
            self.error = str(error)

    def stop(self) -> None:
        self._stop.set()
        self.join(timeout=5)

    def ticks_at(self, when: float) -> int:
        """Cumulative ticks at the last sample taken at or before `when`."""
        with self.lock:
            samples = list(self.cpu)
        value = None
        for at, ticks in samples:
            if at <= when:
                value = ticks
            else:
                break
        if value is None:
            raise ValueError("no CPU sample before the requested time")
        return value

    def peak_pss_kib(self, start: float, end: float) -> int | None:
        with self.lock:
            values = [pss for at, pss in self.pss if start <= at <= end]
        return max(values) if values else None

    def last_pss_kib(self, before: float) -> int | None:
        with self.lock:
            values = [pss for at, pss in self.pss if at <= before]
        return values[-1] if values else None

    def latest(self) -> tuple[float, int] | None:
        with self.lock:
            return self.cpu[-1] if self.cpu else None


def utilization(ticks: int, seconds: float, ticks_per_second: int) -> float:
    """CPU use in percent of one logical CPU."""
    if seconds <= 0 or ticks < 0 or ticks_per_second <= 0:
        raise ValueError("invalid CPU interval")
    return ticks / ticks_per_second / seconds * 100
