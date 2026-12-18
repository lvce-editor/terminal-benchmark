"""Deterministic terminal workloads.

Fixtures are generated from a fixed seed so every editor, trial and run prints
byte-identical output. Their SHA-256 is recorded with each result.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import random

WORDS = (
    "const let function return import export async await class extends interface type "
    "editor terminal buffer render scroll glyph cursor line column token parser worker "
    "process stream chunk write flush resize theme color font ligature unicode emoji "
    "0 1 2 42 255 1024 65536 true false null undefined error warning info debug trace"
).split()

MIB = 1024 * 1024


@dataclass(frozen=True)
class Workload:
    name: str
    description: str
    # Command run by the benchmark shell; {fixture} is replaced by the fixture path.
    command: str
    fixture: str | None
    size_bytes: int


def _line(rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.08:
        count = 0
    elif roll < 0.97:
        count = rng.randint(1, 18)
    else:
        # Rare very long lines exercise wrapping.
        count = rng.randint(80, 400)
    return " ".join(rng.choice(WORDS) for _ in range(count))


def plain_text(size: int, seed: int = 1) -> bytes:
    rng = random.Random(seed)
    parts: list[str] = []
    total = 0
    while total < size:
        line = _line(rng) + "\n"
        parts.append(line)
        total += len(line)
    return "".join(parts).encode()[:size]


def _sgr(rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.5:
        return f"\x1b[{rng.choice([31, 32, 33, 34, 35, 36, 37, 90, 91, 92, 93, 94, 95, 96])}m"
    if roll < 0.7:
        return f"\x1b[1;{rng.randint(30, 37)}m"
    if roll < 0.85:
        return f"\x1b[38;5;{rng.randint(16, 231)}m"
    return f"\x1b[38;2;{rng.randint(0, 255)};{rng.randint(0, 255)};{rng.randint(0, 255)}m"


def ansi_text(size: int, seed: int = 2) -> bytes:
    """Log-like output where most tokens change color, like compiler or test output."""
    rng = random.Random(seed)
    parts: list[str] = []
    total = 0
    while total < size:
        words = _line(rng).split(" ") if rng.random() > 0.05 else []
        line = "".join(f"{_sgr(rng)}{word}\x1b[0m " for word in words if word) + "\n"
        parts.append(line)
        total += len(line.encode())
    data = "".join(parts).encode()[:size]
    # Never end inside an escape sequence or a line.
    return data[: data.rfind(b"\n") + 1]


def seq_bytes(count: int) -> int:
    return sum(len(str(number)) + 1 for number in range(1, count + 1))


def default_workloads(fixture_dir: Path, scale: float = 1.0) -> tuple[list[Workload], dict[str, str]]:
    """Write fixtures and return workloads plus fixture checksums."""
    fixture_dir.mkdir(parents=True, exist_ok=True)
    plain = plain_text(int(64 * MIB * scale))
    ansi = ansi_text(int(32 * MIB * scale))
    seq_count = int(4_000_000 * scale)
    files = {"plain.txt": plain, "ansi.txt": ansi}
    checksums = {}
    for name, data in files.items():
        (fixture_dir / name).write_bytes(data)
        checksums[name] = hashlib.sha256(data).hexdigest()
    workloads = [
        Workload("plain", "cat of deterministic plain text with short and occasional very long lines",
                 f"cat {fixture_dir / 'plain.txt'}", "plain.txt", len(plain)),
        Workload("ansi", "cat of deterministic log-like text with a color change on nearly every word",
                 f"cat {fixture_dir / 'ansi.txt'}", "ansi.txt", len(ansi)),
        Workload("seq", f"seq 1 {seq_count}: many short lines, scroll-dominated",
                 f"seq 1 {seq_count}", None, seq_bytes(seq_count)),
    ]
    return workloads, checksums
