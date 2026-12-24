"""Minimal UCI engine wrapper (thread-safe).

Works with Fairy-Stockfish (``UCI_Variant makruk``) or any UCI engine that
supports Makruk.
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

log = logging.getLogger("engine")


@dataclass
class Analysis:
    best: str = ""                       # UCI best move, e.g. "d1e2"
    score: Optional[int] = None          # centipawns, from side-to-move POV
    mate: Optional[int] = None           # mate in N (side to move), if any
    depth: int = 0
    pv: List[str] = field(default_factory=list)


class Engine:
    def __init__(self, path: str, variant: str = "makruk", threads: int = 1,
                 hash_mb: int = 64, options: Optional[Dict[str, str]] = None):
        self.path = self._resolve(path)
        self.variant = variant
        self.threads = max(1, int(threads))
        self.hash_mb = max(16, int(hash_mb))
        self.options = dict(options or {})
        self.proc: Optional[subprocess.Popen] = None
        self._q: "queue.Queue[str]" = queue.Queue()
        self._lock = threading.RLock()
        self._reader: Optional[threading.Thread] = None

    # ── helpers ──────────────────────────────────────────────────────
    @staticmethod
    def _resolve(path: str) -> str:
        p = os.path.expanduser(path.strip())
        if os.path.sep in p or "/" in p:
            return p
        return shutil.which(p) or p

    def _send(self, line: str):
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("engine is not running")
        log.debug(">> %s", line)
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def _read_until(self, predicate, timeout: float):
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self._q.get(timeout=0.1)
            except queue.Empty:
                if self.proc and self.proc.poll() is not None:
                    raise RuntimeError("engine process exited")
                continue
            log.debug("<< %s", line)
            if predicate(line):
                return line
        raise TimeoutError("engine did not answer in time")

    # ── lifecycle ────────────────────────────────────────────────────
    def start(self):
        with self._lock:
            if not os.path.exists(self.path):
                raise FileNotFoundError(f"engine not found: {self.path}")
            if not os.access(self.path, os.X_OK):
                try:
                    os.chmod(self.path, 0o755)
                except Exception:
                    pass
            self.proc = subprocess.Popen(
                [self.path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1,
                cwd=os.path.dirname(self.path) or None)
            self._q = queue.Queue()

            def _pump(proc=self.proc, q=self._q):
                try:
                    for line in proc.stdout:
                        q.put(line.strip())
                except Exception:
                    pass

            self._reader = threading.Thread(target=_pump, daemon=True)
            self._reader.start()
            self._send("uci")
            self._read_until(lambda l: l.strip() == "uciok", 15)
            if self.variant:
                self._send(f"setoption name UCI_Variant value {self.variant}")
            self._send(f"setoption name Threads value {self.threads}")
            self._send(f"setoption name Hash value {self.hash_mb}")
            for k, v in self.options.items():
                if k in ("UCI_Variant", "Threads", "Hash"):
                    continue
                self._send(f"setoption name {k} value {v}")
            self._new_game()
            self._send("isready")
            self._read_until(lambda l: l.strip() == "readyok", 15)
            log.info("engine ready: %s (%s)", os.path.basename(self.path),
                     self.variant or "default")

    def _new_game(self):
        self._send("ucinewgame")

    def stop(self):
        with self._lock:
            if self.proc:
                try:
                    self._send("quit")
                    self.proc.wait(timeout=3)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                self.proc = None

    # ── search ───────────────────────────────────────────────────────
    def analyse(self, fen: str, movetime_ms: int,
                new_game: bool = False) -> Analysis:
        movetime_ms = max(20, int(movetime_ms))
        with self._lock:
            if not self.proc or self.proc.poll() is not None:
                self.start()
            # drain stale output
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            if new_game:
                self._new_game()
            self._send(f"position fen {fen}")
            self._send(f"go movetime {movetime_ms}")
            out = Analysis()
            deadline = time.time() + movetime_ms / 1000.0 + 10.0
            best = ""
            while time.time() < deadline:
                try:
                    line = self._q.get(timeout=0.1)
                except queue.Empty:
                    if self.proc.poll() is not None:
                        break
                    continue
                if line.startswith("info") and " score " in line:
                    parts = line.split()
                    try:
                        i = parts.index("score")
                        if parts[i + 1] == "cp":
                            out.score = int(parts[i + 2])
                            out.mate = None
                        elif parts[i + 1] == "mate":
                            out.mate = int(parts[i + 2])
                            out.score = None
                    except Exception:
                        pass
                    try:
                        out.depth = int(parts[parts.index("depth") + 1])
                    except Exception:
                        pass
                    if " pv " in line:
                        pv = line.split(" pv ", 1)[1].split()
                        if pv:
                            out.pv = pv
                elif line.startswith("bestmove"):
                    parts = line.split()
                    best = parts[1] if len(parts) > 1 else ""
                    break
            out.best = best
            return out
