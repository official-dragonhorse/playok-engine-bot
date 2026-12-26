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


def ensure_engine(path: str, url: str = "", sha256: str = "") -> str:
    """Make sure the engine binary exists; download it from ``url`` if not.

    This lets the container run with a plain (named) volume — no host bind
    mount is needed to get an engine onto the server.
    """
    import hashlib
    import requests

    path = os.path.expanduser(path.strip())
    if os.path.exists(path) and os.path.getsize(path) > 4096:
        try:
            os.chmod(path, os.stat(path).st_mode | 0o111)
        except Exception:
            pass
        return path
    if not url:
        raise FileNotFoundError(
            f"engine not found at {path} and ENGINE_URL is empty")
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".part"
    log.info("downloading engine: %s -> %s", url, path)
    r = requests.get(url, timeout=180, stream=True,
                     headers={"User-Agent": "vantroot-bot/1.0"})
    r.raise_for_status()
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(1 << 16):
            if chunk:
                f.write(chunk)
    if sha256:
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        if h.hexdigest().lower() != sha256.strip().lower():
            os.remove(tmp)
            raise RuntimeError("engine download checksum mismatch")
    os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    log.info("engine downloaded (%d bytes)", os.path.getsize(path))
    return path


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
            self._stop_locked()

    def _stop_locked(self):
        proc = self.proc
        self.proc = None
        if not proc:
            return
        try:
            if proc.poll() is None:
                proc.stdin.write("quit\n")
                proc.stdin.flush()
                proc.wait(timeout=2)
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        for fn in (lambda: proc.stdin.close(), lambda: proc.wait(timeout=1)):
            try:
                fn()
            except Exception:
                pass

    def _restart_locked(self):
        log.warning("restarting engine process")
        self._stop_locked()
        try:
            self.start()
        except Exception as e:
            log.error("engine restart failed: %s", e)

    def restart(self):
        with self._lock:
            self._restart_locked()

    # ── search ───────────────────────────────────────────────────────
    @staticmethod
    def position_command(fen: str, moves: Optional[List[str]] = None,
                         start_fen: str = "") -> str:
        """Build the UCI ``position`` command.

        When the full move list of the game is known (``moves`` is not None)
        it is sent as ``position fen <start_fen> moves <m1> <m2> ...`` so the
        engine has the real game history (repetition detection, 50-move /
        counting rules) instead of only the current placement.  Otherwise
        the plain ``position fen <fen>`` fallback is used.
        """
        if moves is not None:
            ms = " ".join(m for m in moves if m)
            if start_fen:
                return (f"position fen {start_fen} moves {ms}" if ms
                        else f"position fen {start_fen}")
            return f"position startpos moves {ms}" if ms else "position startpos"
        return f"position fen {fen}"

    def analyse(self, fen: str, movetime_ms: int,
                new_game: bool = False,
                hard_timeout: float = 0.0,
                moves: Optional[List[str]] = None,
                start_fen: str = "") -> Analysis:
        """Search for ``movetime_ms`` and return the best move + eval.

        ``fen`` is the current position.  If the game's move history is
        known, pass it as ``moves`` (UCI strings from ``start_fen``, or from
        the standard start position when ``start_fen`` is empty) and the
        engine gets ``position fen <start_fen> moves <history>``; otherwise
        only ``position fen <fen>`` is sent.

        An ``isready``/``readyok`` barrier is placed before every search so
        output from an older search (e.g. a late ``bestmove`` after a
        timeout) can never be mistaken for this search's answer.  Any
        timeout or engine failure restarts the engine process.
        """
        movetime_ms = max(20, int(movetime_ms))
        with self._lock:
            if not self.proc or self.proc.poll() is not None:
                self._restart_locked()
            if not self.proc:
                return Analysis()
            try:
                if new_game:
                    self._new_game()
                limit = float(hard_timeout) if hard_timeout and hard_timeout > 0 \
                    else movetime_ms / 1000.0 + 8.0
                self._send(self.position_command(fen, moves, start_fen))
                self._send("isready")
                self._read_until(lambda l: l.strip() == "readyok",
                                 min(15.0, max(0.8, limit)))
                self._send(f"go movetime {movetime_ms}")
                out = Analysis()
                deadline = time.time() + limit
                got = False
                while time.time() < deadline:
                    try:
                        line = self._q.get(timeout=0.1)
                    except queue.Empty:
                        if self.proc.poll() is not None:
                            raise RuntimeError("engine exited during search")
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
                        out.best = parts[1] if len(parts) > 1 else ""
                        got = True
                        break
                if not got or not out.best or out.best in ("(none)", "0000"):
                    log.warning("engine gave no usable move for %s — restarting",
                                fen.split(" ")[0][:40])
                    self._restart_locked()
                    return Analysis()
                return out
            except Exception as e:
                log.warning("engine error (%s) — restarting", e)
                self._restart_locked()
                return Analysis()
