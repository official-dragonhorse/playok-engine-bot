"""
Vantroot PlayOK Makruk bot.

- sits at the configured PlayOK table (via the page's own WebSocket),
- presses START,
- plays Makruk with a UCI engine within the configured think time,
- chats: greets new joiners, answers messages with DeepSeek,
  uses the engine evaluation / best line when asked about the game,
  and answers "who made you" with the Vantroot team.
"""

from __future__ import annotations

import logging
import os
import queue
import random
import re
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from chat_ai import (GameContext, build_user_content, call_deepseek,
                     classify, describe_pv, fmt_eval, is_thai, score_to_white)
from config import load_config
from engine import Analysis, Engine, ensure_engine
from makruk_state import (STARTING_FEN, MakrukBoard, algebraic_to_square,
                          square_to_algebraic)
from playok import LoginError, PlayOKSession, kill_browser_processes

log = logging.getLogger("bot")

# PlayOK image index -> FEN letter (index = 7*colour + type, 6/13 are the
# promoted-pawn drawing, also a met)
PIECE_BY_INDEX = {
    0: "P", 1: "M", 2: "N", 3: "S", 4: "R", 5: "K", 6: "M",
    7: "p", 8: "m", 9: "n", 10: "s", 11: "r", 12: "k", 13: "m",
}
PIECE_TH = {"K": "ขุน", "M": "เม็ด", "S": "โคน", "N": "ม้า", "R": "เรือ", "P": "เบี้ย"}


def _is_placeholder(name: str) -> bool:
    n = (name or "").strip()
    return (not n) or n in ("--", "-") or bool(re.fullmatch(r"#\d+", n))


def _is_white_swatch(sw: str) -> bool:
    m = re.findall(r"\d+", sw or "")
    return len(m) >= 3 and int(m[0]) > 180 and int(m[1]) > 180 and int(m[2]) > 180


def board_from_pieces(pieces: List[dict], my_color: str) -> MakrukBoard:
    board = MakrukBoard()
    board.board = [None] * 64
    for p in pieces:
        letter = PIECE_BY_INDEX.get(int(p.get("i", -1)))
        if not letter:
            continue
        c, r = int(p["c"]), int(p["r"])
        if my_color == "w":
            col, row = c, 7 - r
        else:
            col, row = 7 - c, r
        board.board[row * 8 + col] = letter
    return board


def describe_diff(old: MakrukBoard, new: MakrukBoard) -> Optional[str]:
    try:
        removed, appeared = [], []
        for i in range(64):
            a, b = old.board[i], new.board[i]
            if a != b:
                if a is not None:
                    removed.append((i, a))
                if b is not None:
                    appeared.append((i, b))
        if len(removed) == 1 and len(appeared) == 1:
            (fi, fp), (ti, tp) = removed[0], appeared[0]
            name = PIECE_TH.get(fp.upper(), "?")
            return f"{name} {square_to_algebraic(fi)}→{square_to_algebraic(ti)}"
        if len(removed) == 2 and len(appeared) == 1:
            ti, tp = appeared[0]
            for fi, fp in removed:
                if fi != ti and fp.upper() == tp.upper():
                    name = PIECE_TH.get(fp.upper(), "?")
                    return f"{name} {square_to_algebraic(fi)}→{square_to_algebraic(ti)}"
    except Exception:
        pass
    return None


def _diff_mover(old: MakrukBoard, new: MakrukBoard) -> Optional[str]:
    """Colour ('w'/'b') of the piece that just moved, if unambiguous."""
    try:
        removed, appeared = [], []
        for i in range(64):
            a, b = old.board[i], new.board[i]
            if a != b:
                if a is not None:
                    removed.append((i, a))
                if b is not None:
                    appeared.append((i, b))
        if len(appeared) != 1:
            return None
        ti, tp = appeared[0]
        for fi, fp in removed:
            if fi != ti and fp.lower() == tp.lower():
                return "w" if fp.isupper() else "b"
    except Exception:
        pass
    return None


STARTING_PLACEMENT = STARTING_FEN.split()[0]


def diff_to_uci(old: MakrukBoard, new: MakrukBoard) -> Optional[str]:
    """Derive the UCI move (e.g. ``g1e2``) that turns ``old`` into ``new``.

    Works for normal moves, captures and pawn promotions (a white pawn
    reaching rank 6 becomes a met ``M``; black pawns likewise become ``m``).
    Returns None when the difference is not exactly one unambiguous move.
    """
    try:
        removed, appeared = [], []
        for i in range(64):
            a, b = old.board[i], new.board[i]
            if a != b:
                if a is not None:
                    removed.append((i, a))
                if b is not None:
                    appeared.append((i, b))
        if len(appeared) != 1:
            return None
        ti, tp = appeared[0]
        cands = []
        for fi, fp in removed:
            if fi == ti:
                continue                    # piece captured on the destination
            if fp == tp:
                cands.append(fi)
            elif fp.upper() == "P" and tp.upper() == "M" \
                    and fp.isupper() == tp.isupper():
                cands.append(fi)            # pawn promotion to met
        if len(cands) != 1:
            return None
        return square_to_algebraic(cands[0]) + square_to_algebraic(ti)
    except Exception:
        return None


def apply_uci_raw(board: MakrukBoard, uci: str) -> bool:
    """Apply a UCI move to ``board`` (no legality check, validates the piece).

    Used to replay the game's move history and to reconstruct an opponent
    reply that arrived in the same poll interval as our own move.
    """
    try:
        uci = (uci or "").strip()
        if len(uci) < 4:
            return False
        frm = algebraic_to_square(uci[0:2])
        to = algebraic_to_square(uci[2:4])
        piece = board.board[frm]
        if not piece or piece.isupper() != (board.side_to_move == "w"):
            return False
        occ = board.board[to]
        if occ is not None and occ.isupper() == piece.isupper():
            return False
        board.board[to] = piece
        board.board[frm] = None
        if piece.upper() == "P":
            promote_rank = 5 if piece.isupper() else 2
            if to // 8 == promote_rank:
                board.board[to] = "M" if piece.isupper() else "m"
        board.side_to_move = "b" if board.side_to_move == "w" else "w"
        return True
    except Exception:
        return False


def replay_uci_moves(moves: List[str], fen: str) -> bool:
    """True when ``moves`` (from the initial position) reach ``fen``."""
    try:
        board = MakrukBoard()
        for m in moves:
            if not apply_uci_raw(board, m):
                return False
        want = (fen or "").split()
        got = board.get_fen().split()
        return bool(want) and want[0] == got[0] \
            and (len(want) < 2 or want[1] == got[1])
    except Exception:
        return False


# Allowed values of the PlayOK table settings panel.
TABLE_TIMES = ("3", "5", "7", "10", "15", "20", "30")
TABLE_RATINGS = ("public", "1200+", "1350+", "1500+", "1650+", "1800+",
                 "1950+", "2100+", "private")


def normalize_table_time(value: str) -> Optional[str]:
    """'15' / '15m' / '15 min' -> '15'.  None = not set, '' = invalid."""
    t = (value or "").strip().lower()
    if not t:
        return None
    t = re.sub(r"\s*(minutes|minute|mins|min|m)$", "", t).strip()
    return t if t in TABLE_TIMES else ""


def normalize_table_rating(value: str) -> Optional[str]:
    """'1350+' / '1350' / 'public' / 'private' -> panel text.

    None = not set, '' = invalid.
    """
    t = (value or "").strip().lower().replace(" ", "")
    if not t:
        return None
    if t in ("any", "all", "none", "rating", "everyone"):
        return "public"
    if t.isdigit():
        t += "+"
    return t if t in TABLE_RATINGS else ""


def parse_clock(clock: str) -> Optional[int]:
    """Parse "10:00" / "0:07" into seconds."""
    try:
        t = (clock or "").strip().split()[-1]
        if ":" in t:
            m, s = t.split(":", 1)
            return int(m) * 60 + int(s)
        return int(float(t))
    except Exception:
        return None


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.table_id = str(cfg.table_id).lstrip("#")
        self.engine = Engine(cfg.engine_path, cfg.engine_variant,
                             cfg.engine_threads, cfg.engine_hash,
                             cfg.engine_options)
        self.session: Optional[PlayOKSession] = None
        self.my_seat: Optional[int] = None
        self.my_name = ""
        self.my_color = "w"
        self.board = MakrukBoard()
        self.have_board = False
        self.last_board_key = None
        self.last_moved_key = None
        self.moves: List[str] = []            # human-readable (Thai) moves
        # UCI move history of the current game, from the initial position.
        # Sent to the engine as "position fen <start> moves ..." so it sees
        # the real game history (repetition / counting rules) instead of
        # only the current placement.  history_ok is False when the history
        # is unknown or inconsistent (e.g. joined mid-game) -> plain FEN.
        self.uci_history: List[str] = []
        self.history_ok = False
        self._last_move_uci = ""              # our last move that landed
        self.last_eval: Optional[Dict] = None
        self.greeted = set()
        # Our own PlayOK name is known from the login before we even sit;
        # combined with the sent-text list below this prevents the bot from
        # replying to its own chat messages.
        self.my_name = (cfg.username or "").strip()
        self.sent_echoes: List[Tuple[str, float]] = []
        self._bot_senders = set()
        self.ignore_users = {u.strip().lower()
                             for u in (getattr(cfg, "ignore_users", "") or "").split(",")
                             if u.strip()}
        self._sender_reply_log: Dict[str, List[float]] = {}
        self.chat_mark = None                 # (first_text, count)
        self.chat_history: List[str] = []
        self.replies: "queue.Queue[str]" = queue.Queue()
        self.last_reply_at = 0.0
        self.last_start_at = 0.0
        self.last_sit_at = 0.0
        self.last_open_at = 0.0
        self.sem = threading.Semaphore(2)
        self._recent_senders: Dict[str, float] = {}
        self._move_retries = 0
        self._move_retries_max = 4
        self._my_turn_flag = False
        self._opp_turn_flag = False
        self._need_reload = False
        # Table binding: False until the bot is at its table (or has created
        # the table at startup because TABLE_ID was missing).  Once bound,
        # with STAY_AT_TABLE=true the bot never creates or joins another
        # table by itself.
        self._table_locked = False
        self._gone_log_at = 0.0
        # Table settings (time control, rating/visibility restriction).
        # The bot remembers the settings its table had when it arrived and
        # restores them if PlayOK resets them (env TABLE_TIME / TABLE_RATING
        # override the remembered values).
        self._want_tg = normalize_table_time(cfg.table_time)
        self._want_ttype = normalize_table_rating(cfg.table_rating)
        if self._want_tg == "":
            log.error("TABLE_TIME=%r is invalid (use one of %s) — ignored",
                      cfg.table_time, ", ".join(TABLE_TIMES))
            self._want_tg = None
        if self._want_ttype == "":
            log.error("TABLE_RATING=%r is invalid (use one of %s) — ignored",
                      cfg.table_rating, ", ".join(TABLE_RATINGS))
            self._want_ttype = None
        self._reset_settings_tracking()
        # Pending move bookkeeping.  A move is attempted once per board
        # position and retried (same position, still our turn) if the clicks
        # did not register — PlayOK sometimes misses clicks on a slow or busy
        # page, and previously the bot never retried, letting the clock run
        # out.
        self._pending_key = None
        self._pending_uci = ""
        self._last_attempt_at = 0.0
        self._retry_gap = 1.6
        self._turn_key = None
        self._turn_since = 0.0
        # Page freshness tracking
        self._state_sig = None
        self._state_changed_at = time.time()
        # Watchdog heartbeat
        self._hb = time.time()
        self._wd_stop = threading.Event()
        self._wd_kills = 0
        self._watchdog_started = False

    # ── watchdog ─────────────────────────────────────────────────────
    def _beat(self):
        self._hb = time.time()

    def _reset_game_state(self):
        self.last_board_key = None
        self.last_moved_key = None
        self._pending_key = None
        self._pending_uci = ""
        self._last_attempt_at = 0.0
        self._turn_key = None
        self._turn_since = 0.0
        self._move_retries = 0
        self._my_turn_flag = False
        self._opp_turn_flag = False
        self.have_board = False
        self.moves = []
        self.uci_history = []
        self.history_ok = False
        self._last_move_uci = ""

    def _start_watchdog(self):
        if self._watchdog_started:
            return
        self._watchdog_started = True
        self._wd_stop.clear()

        def loop():
            limit = float(self.cfg.stall_timeout_s)
            while not self._wd_stop.wait(5.0):
                silent = time.time() - self._hb
                if silent <= limit:
                    self._wd_kills = 0
                    continue
                self._wd_kills += 1
                log.error("no progress for %.0fs (Playwright call stuck?) — "
                          "killing browser processes to force a reconnect "
                          "(try %d)", silent, self._wd_kills)
                try:
                    exe = os.path.basename(self.engine.path or "")
                    n = kill_browser_processes(exclude=(exe,) if exe else ())
                    log.warning("watchdog killed %d browser process(es)", n)
                except Exception as e:
                    log.warning("watchdog kill failed: %s", e)
                self._hb = time.time()
                if self._wd_kills >= 4:
                    log.critical("bot is still stuck after %d recovery "
                                 "attempts — exiting so the container can "
                                 "restart", self._wd_kills)
                    try:
                        self.engine.stop()
                    except Exception:
                        pass
                    os._exit(1)
                time.sleep(4.0)

        threading.Thread(target=loop, name="watchdog", daemon=True).start()

    # ── connection ───────────────────────────────────────────────────
    def _lock_table(self, s=None):
        """Bind the bot to its current table (no auto-create / auto-switch)."""
        if not self._table_locked:
            self._table_locked = True
            log.info("bound to table #%s — the bot will stay at this table "
                     "(never creates or joins another table by itself)",
                     self.table_id)
        if s is not None and self.cfg.stay_at_table:
            try:
                s.allow_create = False
            except Exception:
                pass

    def _reset_settings_tracking(self):
        self._set_snapshot = None
        self._set_last = None
        self._set_warned = None
        self._set_give_up = set()
        self._set_wait_rating_since = {}
        self._set_checked_at = 0.0
        self._set_apply_at = 0.0

    def _new_table_room(self) -> str:
        """Room in which NEW_TABLE should create the table."""
        r = (getattr(self.cfg, "room_id", "") or "").strip().lstrip("#")
        if r:
            return r
        tid = (self.table_id or str(self.cfg.table_id or "")).strip().lstrip("#")
        try:
            return str((int(tid) // 100) * 100)
        except Exception:
            return ""

    def _connect(self):
        self._beat()
        if self.session:
            try:
                self.session.close()
            except Exception:
                pass
        self._beat()
        self.session = PlayOKSession(self.cfg)
        force_new = bool(self.cfg.new_table and not self._table_locked)
        if force_new:
            # NEW_TABLE: open a fresh table ourselves -> the bot is its
            # creator/owner, so its settings stay under the bot's control.
            self.session.force_create = True
            self.session.room_hint = self._new_table_room()
            self.session.allow_create = True
        else:
            # Reconnects must go back to the table we are bound to (which may
            # be a table PlayOK created at startup), not to the original
            # TABLE_ID.
            self.session.table_id = self.table_id
            if self._table_locked:
                self._lock_table(self.session)
        self.session.keepalive = self._beat
        self.session.start()
        new_id = str(self.session.table_id).lstrip("#")
        if new_id != self.table_id:
            if force_new:
                log.info("NEW_TABLE: opened new table #%s — the bot owns it, "
                         "so its time control / rating settings stay as "
                         "configured", new_id)
            else:
                log.warning("table #%s was missing — PlayOK created table #%s "
                            "instead; staying at #%s for this run",
                            self.table_id, new_id, new_id)
            self.table_id = new_id
            self._reset_settings_tracking()
            self._lock_table(self.session)
        self.my_seat = None
        self.my_name = (self.cfg.username or "").strip()
        self.chat_mark = None
        self._reset_game_state()
        self._state_sig = None
        self._state_changed_at = time.time()
        self._need_reload = False
        self._beat()

    def run(self):
        path = ensure_engine(self.cfg.engine_path, self.cfg.engine_url,
                             self.cfg.engine_sha256)
        if path != self.engine.path:
            self.engine = Engine(path, self.cfg.engine_variant,
                                 self.cfg.engine_threads, self.cfg.engine_hash,
                                 self.cfg.engine_options)
        log.info("starting engine: %s", path)
        self.engine.start()
        if not self.cfg.deepseek_api_key:
            log.warning("DEEPSEEK_API_KEY not set — chat answers will be skipped")
        self._start_watchdog()
        try:
            self._connect()
        except LoginError as e:
            log.error("❌ %s", e)
            self.engine.stop()
            raise SystemExit(3)
        while True:
            try:
                self.tick()
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log.exception("loop error: %s", e)
                self._beat()
                time.sleep(1.5)
                try:
                    self._connect()
                except LoginError as e2:
                    log.error("❌ %s", e2)
                    self.engine.stop()
                    raise SystemExit(3)
                except Exception as e2:
                    log.error("reconnect failed: %s", e2)
                    self._beat()
                    time.sleep(5)
            time.sleep(max(0.05, float(self.cfg.poll_s)))

    # ── one loop step ────────────────────────────────────────────────
    @staticmethod
    def _pregame(state) -> bool:
        status = (state.get("status") or "").lower()
        return bool(state.get("start")) or "waiting" in status \
            or "select" in status or "awaiting" in status

    def _page_is_stale(self, state, players) -> bool:
        """Detect a page whose WebSocket no longer updates the DOM.

        Two cases:
        * before a game (waiting for an opponent): the state is unchanged for
          a long time -> reload to get a fresh WebSocket / seat;
        * during a game, on the opponent's turn: their clock should tick
          every second, so a frozen clock means the page is stalled.
        """
        now = time.time()
        pieces = state.get("pieces") or []
        try:
            sig = (state.get("title") or "", state.get("status") or "",
                   bool(state.get("start")),
                   tuple(sorted((int(q["c"]), int(q["r"]), int(q["i"]))
                                for q in pieces)),
                   tuple((q.get("name") or "", q.get("clock") or "",
                          bool(q.get("toMove"))) for q in players))
        except Exception:
            return False
        if sig != self._state_sig:
            self._state_sig = sig
            self._state_changed_at = now
            return False
        idle = now - self._state_changed_at
        if self._pregame(state) or len(pieces) < 2:
            if idle > self.cfg.idle_reload_s:
                log.warning("no change at the table for %.0f min before a "
                            "game — reloading the page for a fresh "
                            "connection", idle / 60.0)
                return True
            return False
        if self.my_seat is None or self.my_seat >= len(players):
            return False
        my_turn = bool(players[self.my_seat].get("toMove"))
        other = 1 - self.my_seat
        opp = players[other] if other < len(players) else {}
        opp_turn = bool(opp.get("toMove"))
        if (not my_turn) and opp_turn \
                and parse_clock(opp.get("clock", "")) is not None \
                and idle > self.cfg.opp_stall_s:
            log.warning("opponent's clock has been frozen at %s for %.0fs — "
                        "the page/WebSocket looks stalled; reloading",
                        opp.get("clock", ""), idle)
            return True
        return False

    def tick(self):
        self._beat()
        s = self.session
        if not self._my_turn_flag:
            self._flush_replies()
        if self._need_reload:
            self._need_reload = False
            log.warning("resyncing the PlayOK page (fresh WebSocket)…")
            if not s.reload():
                raise RuntimeError("page reload failed")
            if s.table_id != self.table_id:
                log.warning("page reload moved to table #%s (was #%s)",
                            s.table_id, self.table_id)
                self.table_id = s.table_id
                self._lock_table(s)
            self._reset_game_state()
            self.my_seat = None
            self.my_name = (self.cfg.username or "").strip()
            self._state_sig = None
            self._state_changed_at = time.time()
            self._beat()
            return
        state = s.read_state()
        if not state:
            raise RuntimeError("could not read the PlayOK page")
        if state.get("app") is False:
            # the page lost the game app (reconnect overlay / kicked out)
            log.warning("PlayOK app view is gone — reloading the page")
            self._need_reload = True
            return
        if not state.get("hasTable"):
            self._state_sig = None
            now = time.time()
            if now - self.last_open_at > 6:
                self.last_open_at = now
                if self.cfg.new_table and not self._table_locked:
                    # startup creation failed earlier (room not ready?) — retry
                    if s.open_new_table(self._new_table_room()) and s.table_id:
                        self.table_id = str(s.table_id).lstrip("#")
                        log.info("NEW_TABLE: opened new table #%s", self.table_id)
                        self._reset_settings_tracking()
                        self._lock_table(s)
                    self._beat()
                    return
                # Only a bot that has not been at its table yet (startup) may
                # ask PlayOK to create a missing table.  Once bound, the bot
                # waits for its own table to reappear instead of wandering
                # off to a freshly created / different table.
                allow = self.cfg.create_table_if_missing and \
                    (not self._table_locked or not self.cfg.stay_at_table)
                opened = bool(self.table_id) and s.open_table(
                    self.table_id, allow_create=allow, quiet=self._table_locked,
                    attempts=4 if not self._table_locked else 2)
                if opened:
                    if s.table_id != self.table_id:
                        log.warning("table #%s does not exist — now at the "
                                    "new table #%s created in the room",
                                    self.table_id, s.table_id)
                        self.table_id = s.table_id
                        self._reset_settings_tracking()
                    self._lock_table(s)
                    self._gone_log_at = 0.0
                elif self._table_locked and self.cfg.stay_at_table \
                        and now - self._gone_log_at > 30:
                    self._gone_log_at = now
                    log.warning("table #%s is not available right now — "
                                "waiting for it to come back (not joining "
                                "any other table)", self.table_id)
            self._beat()
            return
        if not self._table_locked:
            self._lock_table(s)
        players = state.get("players") or []
        if self.my_seat is not None:
            nm = ""
            if self.my_seat < len(players):
                nm = (players[self.my_seat].get("name") or "").strip()
            if _is_placeholder(nm):
                log.info("seat lost (now %r) — will sit again", nm)
                self.my_seat = None
                self.my_name = (self.cfg.username or "").strip()
                self._my_turn_flag = False
                self._opp_turn_flag = False
        if self._page_is_stale(state, players):
            self._need_reload = True
            return
        self._maybe_sit(state, players)
        self._manage_table_settings()
        if self.my_seat is not None and state.get("start") and self.cfg.auto_start:
            if time.time() - self.last_start_at > 1.5:
                self.last_start_at = time.time()
                s.press_start(state)
        self._process_chat(state)
        self._maybe_move(state, players)
        self._beat()

    # ── seating ──────────────────────────────────────────────────────
    def _maybe_sit(self, state, players):
        if self.my_seat is not None or not self.cfg.auto_sit:
            return
        now = time.time()
        if now - self.last_sit_at < 2.0:
            return
        opts = self.session.sit_options()
        if not opts:
            return
        self.last_sit_at = now
        col = self.session.sit(self.cfg.seat)
        time.sleep(0.8)
        st2 = self.session.read_state()
        pl2 = st2.get("players") or []
        if col is None or col >= len(pl2):
            return
        nm = (pl2[col].get("name") or "").strip()
        if _is_placeholder(nm):
            # seat was taken by someone else or the click failed
            return
        self.my_seat = col
        self.my_name = nm
        self.my_color = "w" if _is_white_swatch(pl2[col].get("swatch", "")) else "b"
        log.info("seated at seat #%d as %s (%s)", col + 1, nm,
                 "White" if self.my_color == "w" else "Black")

    # ── table settings (time control, rating/visibility) ─────────────
    def _own_rating(self, opts: dict) -> Optional[int]:
        """The bot's own rating as shown in its table's room-list row."""
        me = (self.cfg.username or "").strip().lower()
        if not me:
            return None
        for p in opts.get("players") or []:
            nm = (p.get("name") or "").strip().lower()
            rat = (p.get("rating") or "").strip()
            if not nm or not rat.isdigit():
                continue
            if nm == me or nm.startswith(me) or me in nm:
                return int(rat)
        return None

    def _apply_table_option(self, which: str, want: str, cur: dict,
                            now: float) -> str:
        if which == "ttype" and want.endswith("+") and want[:-1].isdigit():
            need = int(want[:-1])
            mine = self._own_rating(cur)
            if mine is None:
                # The room-list row with the bot's rating may take a moment
                # to appear after sitting — wait for it before setting a
                # rating restriction.
                since = self._set_wait_rating_since.setdefault(which, now)
                if now - since < 20.0:
                    return "waiting-for-rating"
                if which not in self._set_give_up:
                    self._set_give_up.add(which)
                    log.error("not applying rating restriction %s: could not "
                              "read the bot's own rating — skipped so PlayOK "
                              "cannot remove the bot from the table", want)
                return "skipped"
            self._set_wait_rating_since.pop(which, None)
            if mine <= need:
                # Setting a rating restriction the bot itself does not meet
                # makes PlayOK remove the bot from the table -> never do it.
                # (PlayOK's panel labels like "1350+" are rounded down from
                # the real threshold, so require the rating to be above it.)
                if which not in self._set_give_up:
                    self._set_give_up.add(which)
                    log.error("not applying rating restriction %s: the bot's "
                              "own rating is %d (below %d) — PlayOK would "
                              "remove the bot from the table", want, mine, need)
                return "skipped"
        self._set_wait_rating_since.pop(which, None)
        return self.session.set_table_option(which, want)

    def _manage_table_settings(self):
        """Keep the table's time control / rating restriction as desired.

        The desired values are the env overrides (TABLE_TIME / TABLE_RATING)
        or, when those are not set, what the table had when the bot arrived.
        If PlayOK resets the table settings (e.g. the browser that created
        the table left), they are restored automatically as soon as the bot
        controls the table (its settings selects are enabled).
        """
        now = time.time()
        if now - self._set_checked_at < 2.0:
            return
        self._set_checked_at = now
        s = self.session
        try:
            cur = s.read_options(self.table_id)
        except Exception:
            return
        if not cur or not cur.get("ok"):
            return
        tg, tt = cur.get("tg"), cur.get("ttype")
        if not tg or not tt:
            return
        controls = bool(cur.get("tg_enabled") and cur.get("ttype_enabled"))
        can_apply = controls and self.my_seat is not None
        row_time = (cur.get("row_time") or "").strip() or None

        if self._set_snapshot is None:
            self._set_snapshot = {"tg": tg, "ttype": tt}
            log.info("table settings at our table: time control %s min, "
                     "rating/visibility %s%s (room list: %s)",
                     tg, tt, "" if controls else
                     " [table created by someone else — its browser controls "
                     "the settings]", row_time or "?")
        if self._set_last is not None and (tg, tt) != self._set_last:
            o_tg, o_tt = self._set_last
            log.warning("table settings changed: time control %s min → %s min, "
                        "rating/visibility %s → %s (bot controls the table "
                        "settings: %s)", o_tg, tg, o_tt, tt,
                        "yes" if controls else "no")
        self._set_last = (tg, tt)

        want_tg = self._want_tg or self._set_snapshot.get("tg")
        want_tt = self._want_ttype or self._set_snapshot.get("ttype")
        need = []
        if want_tg and tg != want_tg:
            need.append(("tg", tg, want_tg))
        if want_tt and tt != want_tt:
            need.append(("ttype", tt, want_tt))
        if not need:
            self._set_warned = None
            return
        cur_txt = "time control %s min, rating/visibility %s" % (tg, tt)
        want_txt = "time control %s min, rating/visibility %s" % (
            want_tg or tg, want_tt or tt)
        if not can_apply:
            key = ("wait", tuple(need), controls)
            if self._set_warned != key:
                self._set_warned = key
                if controls:
                    log.warning("table settings are %s but should be %s — "
                                "applying as soon as the bot is seated",
                                cur_txt, want_txt)
                else:
                    log.warning("table settings are %s but should be %s — this "
                                "table is controlled by its creator (the "
                                "browser that opened it); the bot restores "
                                "them automatically once PlayOK gives it "
                                "control of the table.  To keep settings "
                                "permanently, either leave the creating "
                                "browser open or let the bot own the table "
                                "(NEW_TABLE=true with TABLE_TIME / TABLE_RATING)",
                                cur_txt, want_txt)
            return
        if now - self._set_apply_at < 8.0:
            return
        self._set_apply_at = now
        done = []
        for which, old, want in need:
            res = self._apply_table_option(which, want, cur, now)
            done.append("%s %s→%s (%s)" % (which, old, want, res))
        log.warning("restoring table settings: %s", ", ".join(done))
        # verify a moment later (the page re-reads the real values)
        self._set_checked_at = now - 0.5

    # ── chat ─────────────────────────────────────────────────────────
    @staticmethod
    def _norm_text(t: str) -> str:
        t = (t or "").lower()
        t = re.sub(r"[^0-9a-z\u0e00-\u0e7f]+", " ", t)
        return re.sub(r"\s+", " ", t).strip()

    def _is_own_echo(self, text: str) -> bool:
        """True when ``text`` is just our own chat message echoed back."""
        n = self._norm_text(text)
        if not n:
            return False
        now = time.time()
        self.sent_echoes = [(t, ts) for t, ts in self.sent_echoes
                            if now - ts < 180]
        for t, ts in self.sent_echoes:
            if n == t or (len(n) > 6 and (n in t or t in n)):
                return True
        return False

    def _looks_like_bot(self, text: str) -> bool:
        """Detect canned answers of another copy of this bot."""
        low = (text or "").lower()
        for pat in (self.cfg.creator_text_th, self.cfg.creator_text_en):
            p = (pat or "").lower().replace("🤖", "").strip()
            if len(p) > 8 and p in low:
                return True
        g = (self.cfg.greeting_text or "").lower()
        if "{name}" in g:
            pre = g.split("{name}")[0].strip()
            if len(pre) >= 6 and low.startswith(pre):
                return True
        return False

    def _is_me(self, name: str) -> bool:
        low = (name or "").lower()
        return low in ((self.my_name or "").lower(),
                       (self.cfg.username or "").lower())

    def _process_chat(self, state):
        msgs = self.session.read_chat()
        if not msgs:
            return
        first = msgs[0].get("text", "")
        if self.chat_mark is None:
            self.chat_mark = (first, len(msgs))
            return
        m_first, m_len = self.chat_mark
        if first != m_first or len(msgs) < m_len:
            # chat log replaced (new table / new game): skip what is there
            self.chat_mark = (first, len(msgs))
            return
        new = msgs[m_len:]
        self.chat_mark = (first, len(msgs))
        for m in new:
            text = (m.get("text") or "").strip()
            sender = (m.get("sender") or "").strip()
            if not text:
                continue
            # never store / answer our own messages
            if sender and self._is_me(sender):
                continue
            if sender and self._is_own_echo(text):
                log.debug("ignoring own chat echo: %s", text[:60])
                continue
            self.chat_history.append(f"{sender or 'system'}: {text}")
            self.chat_history = self.chat_history[-12:]
            if not sender:
                self._system_line(text)
                continue
            low = sender.lower()
            if low in self.ignore_users:
                continue
            if low in self._bot_senders:
                log.debug("ignoring %s (known bot)", sender)
                continue
            self._handle_player_chat(sender, text)

    def _system_line(self, text: str):
        if not text.startswith("+"):
            return
        m = re.match(r"^\+\s+(\S+)", text)
        if not m:
            return
        name = m.group(1)
        low = text.lower()
        if "join" in low and not self._is_me(name) \
                and name.lower() not in self._bot_senders:
            self._greet(name)

    def _greet(self, name: str):
        if not self.cfg.greet_on_join or not self.cfg.greeting_text:
            return
        if self._is_me(name) or name.lower() in self.ignore_users:
            return
        if name in self.greeted:
            return
        self.greeted.add(name)
        txt = self.cfg.greeting_text.replace("{name}", name)
        log.info("greeting %s", name)
        self.replies.put(txt)

    def _handle_player_chat(self, sender: str, text: str):
        if self._looks_like_bot(text):
            # Another copy of this bot is in the room: never talk to it.
            self._bot_senders.add(sender.lower())
            log.info("ignoring %s — looks like another bot (canned reply)",
                     sender)
            return
        now = time.time()
        hist = [t for t in self._sender_reply_log.get(sender, [])
                if now - t < self.cfg.sender_window_s]
        if hist and now - hist[-1] < self.cfg.per_sender_cooldown_s:
            log.debug("cooldown for %s", sender)
            return
        if len(hist) >= self.cfg.max_replies_per_sender:
            log.debug("reply limit reached for %s", sender)
            return
        hist.append(now)
        self._sender_reply_log[sender] = hist
        kind = classify(text)
        log.info("chat from %s [%s]: %s", sender, kind, text[:100])
        if kind == "creator":
            reply = (self.cfg.creator_text_th if is_thai(text)
                     else self.cfg.creator_text_en)
            self.replies.put(reply)
            return
        snapshot = self.board.copy() if self.have_board else MakrukBoard()
        if not self.have_board:
            snapshot.board = [None] * 64
            snapshot.side_to_move = "w"
        else:
            snapshot.side_to_move = (self.my_color if self._my_turn_flag else
                                     ("b" if self.my_color == "w" else "w"))
        hist = list(self.uci_history) if self.history_ok else None
        threading.Thread(target=self._chat_worker,
                         args=(sender, text, kind, snapshot,
                               list(self.moves[-10:]), self.last_eval, hist),
                         daemon=True).start()

    def _chat_worker(self, sender, text, kind, snapshot, moves, last_eval,
                     hist=None):
        with self.sem:
            try:
                fen = snapshot.get_fen() if any(snapshot.board) else ""
                ctx = GameContext(fen=fen, my_color=self.my_color, moves=moves)
                if kind in ("hint", "eval") and fen:
                    ms = (self.cfg.hint_think_ms if kind == "hint"
                          else self.cfg.eval_think_ms)
                    if hist is not None and not replay_uci_moves(hist, fen):
                        hist = None
                    an = self.engine.analyse(fen, ms, new_game=False,
                                             moves=hist,
                                             start_fen=STARTING_FEN)
                    sc, mt = score_to_white(fen, an.score, an.mate)
                    ctx.eval_score, ctx.eval_mate, ctx.eval_depth = sc, mt, an.depth
                    lang = "th" if is_thai(text) else "en"
                    pv = an.pv or ([an.best] if an.best else [])
                    ctx.bestline = describe_pv(fen, pv, lang=lang)
                    ctx.bestline_uci = pv[:4]
                elif last_eval:
                    ctx.eval_score = last_eval.get("score")
                    ctx.eval_mate = last_eval.get("mate")
                    ctx.eval_depth = last_eval.get("depth", 0)
                content = build_user_content(sender, text, kind, ctx,
                                             self.chat_history)
                log.debug("LLM prompt:\n%s", content)
                reply = call_deepseek(self.cfg, self.cfg.system_prompt, content)
                if reply:
                    self.replies.put(reply)
            except Exception as e:
                log.warning("chat worker failed: %s", e)

    def _flush_replies(self):
        try:
            txt = self.replies.get_nowait()
        except queue.Empty:
            return
        wait = self.cfg.chat_reply_cooldown_s - (time.time() - self.last_reply_at)
        if wait > 0:
            time.sleep(min(wait, 1.0))
        if self.session and self.session.send_chat(txt):
            self.sent_echoes.append((self._norm_text(txt), time.time()))
            self.sent_echoes = self.sent_echoes[-30:]
        self.last_reply_at = time.time()

    # ── game ─────────────────────────────────────────────────────────
    def _movetime(self, players):
        """Return (think_ms, remaining_seconds_or_None) for our side."""
        ms = max(50, int(self.cfg.think_ms))
        remaining = None
        try:
            if self.my_seat is not None:
                remaining = parse_clock(
                    (players[self.my_seat] or {}).get("clock", ""))
        except Exception:
            remaining = None
        if remaining is not None:
            budget = int(remaining * 1000) - 900      # safety margin
            if self.cfg.time_fraction > 0:
                budget = min(budget,
                             int(remaining * 1000 * self.cfg.time_fraction))
            ms = max(60, min(ms, budget))
        return ms, remaining

    @staticmethod
    def _legal_uci(board: MakrukBoard, uci: str) -> bool:
        try:
            frm = algebraic_to_square(uci[0:2])
            to = algebraic_to_square(uci[2:4])
            return board.is_legal_move(frm, to)
        except Exception:
            return False

    @staticmethod
    def _fallback_move(board: MakrukBoard) -> str:
        """Any legal move — used if the engine cannot answer in time."""
        try:
            moves = board.get_all_legal_moves()
            if moves:
                frm, to = random.choice(moves)
                return square_to_algebraic(frm) + square_to_algebraic(to)
        except Exception:
            pass
        return ""

    def _maybe_move(self, state, players):
        pieces = state.get("pieces") or []
        if self.my_seat is None or len(pieces) < 2 or self.my_seat >= len(players):
            return
        if self._pregame(state):
            self._my_turn_flag = False
            self._opp_turn_flag = False
            if self.have_board or self.last_board_key is not None \
                    or self.uci_history or self.history_ok:
                self._reset_game_state()
            return
        key = tuple(sorted((int(p["c"]), int(p["r"]), int(p["i"]))
                           for p in pieces))
        now = time.time()
        my_turn = bool(players[self.my_seat].get("toMove"))
        other = 1 - self.my_seat
        opp_turn = (bool((players[other] or {}).get("toMove"))
                    if other < len(players) else False)
        self._opp_turn_flag = opp_turn

        if key == self.last_board_key:
            # ── the position has not changed since the previous tick ──
            self._my_turn_flag = my_turn
            if not my_turn:
                self._turn_key = None
                return
            if self._turn_key != key:
                self._turn_key = key
                self._turn_since = now
            if key == self.last_moved_key:
                # We already played from this position, yet the page still
                # says it is our turn: the move was rejected, or the page
                # did not process it.  Wait a few seconds, then play again.
                if now - self._turn_since < 8.0:
                    return
                log.warning("still our turn %.0fs after our move — the move "
                            "was not accepted; retrying",
                            now - self._turn_since)
                self.last_moved_key = None
                self._pending_key = None
                self._pending_uci = ""
            if self._pending_key != key:
                self._pending_key = key
                self._pending_uci = ""
                self._last_attempt_at = 0.0
            if now - self._last_attempt_at < self._retry_gap:
                return
            log.warning("still our turn on the same position — retrying "
                        "the move")
            self._perform_move(state, players, key)
            return

        # ── the board changed: rebuild our model of the position ─────
        new_board = board_from_pieces(pieces, self.my_color)
        mover = _diff_mover(self.board, new_board) if self.have_board else None
        fresh_start = new_board.get_fen().split()[0] == STARTING_PLACEMENT
        if fresh_start:
            # A new game starts from the initial position: start a fresh
            # UCI move history (repetition history starts over too).
            if self.uci_history:
                log.info("new game detected — move history reset "
                         "(previous game had %d moves)", len(self.uci_history))
            self.uci_history = []
            self.history_ok = True
            self.moves = []
            self._last_move_uci = ""
        elif self.have_board:
            mv = describe_diff(self.board, new_board)
            if mv:
                self.moves.append(mv)
                self.moves = self.moves[-40:]
                log.info("move played: %s", mv)
            du = diff_to_uci(self.board, new_board)
            extra: List[str] = []
            if not du and self._last_move_uci \
                    and self.last_moved_key == self.last_board_key:
                # Our move and the opponent's instant reply both arrived
                # between two polls: apply our known move first, then decode
                # the opponent's reply from the remaining difference.
                mid = self.board.copy()
                if apply_uci_raw(mid, self._last_move_uci):
                    du = diff_to_uci(mid, new_board)
                    if du:
                        extra = [self._last_move_uci]
                        log.debug("decoded two plies at once: %s + %s",
                                  self._last_move_uci, du)
            if self.history_ok:
                if du:
                    self.uci_history.extend(extra)
                    self.uci_history.append(du)
                else:
                    log.warning("could not decode the last move from the board"
                                " (%s) — the engine will get the position "
                                "without move history", mv or "multi-square change")
                    self.uci_history = []
                    self.history_ok = False
        else:
            # first board seen this game, but not the initial position
            # (we joined/reloaded in the middle of a game): history unknown
            self.uci_history = []
            self.history_ok = False
        if my_turn:
            stm = self.my_color
        elif opp_turn:
            stm = "b" if self.my_color == "w" else "w"
        elif mover:
            stm = "b" if mover == "w" else "w"
        else:
            stm = "b" if self.board.side_to_move == "w" else "w"
        new_board.side_to_move = stm
        self.board = new_board
        self.have_board = True
        self.last_board_key = key

        # The "to move" arrow is the primary turn indicator.  If it is
        # missing/stale right after the opponent's move, infer that it is
        # our turn from the board difference instead of waiting forever.
        if not my_turn and mover is not None and mover != self.my_color:
            log.info("turn arrow not shown after the opponent's move — "
                     "it is our turn")
            my_turn = True
        self._my_turn_flag = my_turn
        if not my_turn:
            self._pending_key = None
            self._pending_uci = ""
            self._turn_key = None
            return
        if key == self.last_moved_key:
            # Board changed but it is the very position we already moved
            # from (e.g. the move was rejected and the display stayed) —
            # allow playing again.
            self.last_moved_key = None
        self._pending_key = key
        self._pending_uci = ""
        self._last_attempt_at = 0.0
        self._turn_key = key
        self._turn_since = now
        self._perform_move(state, players, key)

    def _history_for(self, fen: str) -> Optional[List[str]]:
        """The game's UCI move list if it provably replays to ``fen``."""
        if not self.history_ok:
            return None
        if replay_uci_moves(self.uci_history, fen):
            return list(self.uci_history)
        log.warning("move history (%d moves) does not replay to the current "
                    "position — falling back to position-only search",
                    len(self.uci_history))
        self.uci_history = []
        self.history_ok = False
        return None

    def _perform_move(self, state, players, key):
        new_board = self.board
        movetime, remaining = self._movetime(players)
        urgent = remaining is not None and remaining <= 3

        uci = self._pending_uci
        retry = bool(uci)
        an = Analysis()
        sc = mt = None
        fen = new_board.get_fen()
        hist = self._history_for(fen)
        if not uci:
            if not urgent:
                t0 = time.time()
                hard = max(1.5, movetime / 1000.0 + 2.5)
                if remaining is not None:
                    hard = max(0.8, min(hard, remaining - 0.8))
                for attempt in range(2):
                    an = self.engine.analyse(
                        fen, movetime, new_game=(hist == []),
                        hard_timeout=hard, moves=hist,
                        start_fen=STARTING_FEN)
                    if an.best and self._legal_uci(new_board, an.best):
                        uci = an.best[:4]
                        break
                    if an.best:
                        log.warning("engine returned an illegal move %r — "
                                    "restarting the engine", an.best)
                    self.engine.restart()
                    if time.time() - t0 > max(4.0, movetime / 1000.0 + 2.0):
                        break
            else:
                log.warning("low on time (%ss left) — playing immediately",
                            remaining)

            used_fallback = False
            if not uci:
                # Never lose on time because the engine is stuck or the
                # clock is nearly empty: play any legal move instead.
                uci = self._fallback_move(new_board)
                if not uci:
                    return
                used_fallback = True
                log.warning("engine unavailable — fallback legal move %s", uci)
                self.engine.restart()
            else:
                sc, mt = score_to_white(fen, an.score, an.mate)
                self.last_eval = {"score": sc, "mate": mt, "depth": an.depth}
            self._pending_uci = uci      # reuse if a retry is needed
        else:
            log.warning("retrying move %s on the same position", uci)

        try:
            frm = algebraic_to_square(uci[:2])
            to = algebraic_to_square(uci[2:4])
        except Exception:
            log.warning("bad move %r", uci)
            self._pending_uci = ""
            return
        fr, fc = divmod(frm, 8)
        tr, tc = divmod(to, 8)
        if self.my_color == "w":
            s_cell = (fc, 7 - fr)
            d_cell = (tc, 7 - tr)
        else:
            s_cell = (7 - fc, fr)
            d_cell = (7 - tc, tr)
        hist_txt = ("%d moves" % len(hist)) if hist is not None else "position only"
        if retry:
            log.info("playing %s (retry, clock %ss)", uci, remaining)
        elif used_fallback:
            log.info("playing %s (fallback, %d ms, %s)", uci, movetime,
                     hist_txt)
        else:
            log.info("playing %s  (eval %s, depth %s, %d ms, clock %ss, %s)",
                     uci, fmt_eval(sc, mt), an.depth, movetime, remaining,
                     hist_txt)
        self._last_attempt_at = time.time()
        self.session.click_cell(state, s_cell[0], s_cell[1])
        time.sleep(0.12)
        self.session.click_cell(state, d_cell[0], d_cell[1])

        # Verify the move landed; retry if the click missed.
        time.sleep(0.6)
        try:
            st2 = self.session.read_state()
            p2 = st2.get("pieces") or []
            key2 = tuple(sorted((int(q["c"]), int(q["r"]), int(q["i"]))
                                for q in p2))
        except Exception:
            key2 = None
        if key2 == key:
            self._move_retries += 1
            log.warning("move %s did not register (attempt %d/%d)",
                        uci, self._move_retries, self._move_retries_max)
            self.last_moved_key = None          # keep retrying this position
            if self._move_retries >= self._move_retries_max:
                self._move_retries = 0
                log.warning("move keeps failing — reloading the page and "
                            "restarting the engine")
                self.engine.restart()
                self._pending_key = None
                self._pending_uci = ""
                self._need_reload = True
            else:
                # small backoff that grows with every failed attempt
                self._last_attempt_at = time.time() + 0.4 * self._move_retries
        else:
            self._move_retries = 0
            self.last_moved_key = key
            self._last_move_uci = uci
            self._pending_key = None
            self._pending_uci = ""


# ── entry point ──────────────────────────────────────────────────────
def setup_logging(level: str = "INFO"):
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S", stream=sys.stdout)


def main():
    cfg = load_config()
    setup_logging(cfg.log_level)
    if not cfg.table_id and not (cfg.new_table or cfg.create_table_if_missing):
        log.error("TABLE_ID is not set (e.g. TABLE_ID=109) — or set "
                  "NEW_TABLE=true to let the bot create its own table")
        sys.exit(2)
    bot = Bot(cfg)
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        try:
            bot.engine.stop()
        except Exception:
            pass
        try:
            if bot.session:
                bot.session.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
