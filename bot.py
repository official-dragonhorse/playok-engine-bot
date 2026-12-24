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
import queue
import re
import sys
import threading
import time
from typing import Dict, List, Optional

from chat_ai import (GameContext, build_user_content, call_deepseek,
                     classify, describe_pv, fmt_eval, is_thai, score_to_white)
from config import load_config
from engine import Analysis, Engine, ensure_engine
from makruk_state import (MakrukBoard, algebraic_to_square, square_to_algebraic)
from playok import LoginError, PlayOKSession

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
        self.moves: List[str] = []
        self.last_eval: Optional[Dict] = None
        self.greeted = set()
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
        self._my_turn_flag = False

    # ── connection ───────────────────────────────────────────────────
    def _connect(self):
        if self.session:
            try:
                self.session.close()
            except Exception:
                pass
        self.session = PlayOKSession(self.cfg)
        self.session.start()
        self.table_id = self.session.table_id
        self.my_seat = None
        self.my_name = ""
        self.chat_mark = None
        self.last_board_key = None
        self.last_moved_key = None
        self.have_board = False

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
                time.sleep(1.5)
                try:
                    self._connect()
                except LoginError as e2:
                    log.error("❌ %s", e2)
                    self.engine.stop()
                    raise SystemExit(3)
                except Exception as e2:
                    log.error("reconnect failed: %s", e2)
                    time.sleep(5)
            time.sleep(max(0.05, float(self.cfg.poll_s)))

    # ── one loop step ────────────────────────────────────────────────
    def tick(self):
        s = self.session
        self._flush_replies()
        state = s.read_state()
        if not state or not state.get("hasTable"):
            now = time.time()
            if now - self.last_open_at > 6:
                self.last_open_at = now
                if s.open_table(self.table_id,
                                allow_create=self.cfg.create_table_if_missing):
                    if s.table_id != self.table_id:
                        log.warning("table #%s does not exist — now at the "
                                    "new table #%s created in the room",
                                    self.table_id, s.table_id)
                        self.table_id = s.table_id
            return
        players = state.get("players") or []
        if self.my_seat is not None:
            nm = ""
            if self.my_seat < len(players):
                nm = (players[self.my_seat].get("name") or "").strip()
            if _is_placeholder(nm):
                log.info("seat lost (now %r) — will sit again", nm)
                self.my_seat = None
                self.my_name = ""
        self._maybe_sit(state, players)
        if self.my_seat is not None and state.get("start") and self.cfg.auto_start:
            if time.time() - self.last_start_at > 1.5:
                self.last_start_at = time.time()
                s.press_start(state)
        self._process_chat(state)
        self._maybe_move(state, players)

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

    # ── chat ─────────────────────────────────────────────────────────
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
            self.chat_history.append(f"{sender or 'system'}: {text}")
            self.chat_history = self.chat_history[-12:]
            if not sender:
                self._system_line(text)
            elif sender != self.my_name:
                self._handle_player_chat(sender, text)

    def _system_line(self, text: str):
        if not text.startswith("+"):
            return
        m = re.match(r"^\+\s+(\S+)", text)
        if not m:
            return
        name = m.group(1)
        low = text.lower()
        if "join" in low and name != self.my_name:
            self._greet(name)

    def _greet(self, name: str):
        if not self.cfg.greet_on_join or not self.cfg.greeting_text:
            return
        if name in self.greeted:
            return
        self.greeted.add(name)
        txt = self.cfg.greeting_text.replace("{name}", name)
        log.info("greeting %s", name)
        self.replies.put(txt)

    def _handle_player_chat(self, sender: str, text: str):
        now = time.time()
        last = self._recent_senders.get(sender, 0)
        if now - last < 1.0:
            return
        self._recent_senders[sender] = now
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
        threading.Thread(target=self._chat_worker,
                         args=(sender, text, kind, snapshot,
                               list(self.moves[-10:]), self.last_eval),
                         daemon=True).start()

    def _chat_worker(self, sender, text, kind, snapshot, moves, last_eval):
        with self.sem:
            try:
                fen = snapshot.get_fen() if any(snapshot.board) else ""
                ctx = GameContext(fen=fen, my_color=self.my_color, moves=moves)
                if kind in ("hint", "eval") and fen:
                    ms = (self.cfg.hint_think_ms if kind == "hint"
                          else self.cfg.eval_think_ms)
                    an = self.engine.analyse(fen, ms, new_game=False)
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
        while True:
            try:
                txt = self.replies.get_nowait()
            except queue.Empty:
                return
            wait = self.cfg.chat_reply_cooldown_s - (time.time() - self.last_reply_at)
            if wait > 0:
                time.sleep(min(wait, 1.5))
            if self.session:
                self.session.send_chat(txt)
            self.last_reply_at = time.time()

    # ── game ─────────────────────────────────────────────────────────
    def _movetime(self, players) -> int:
        ms = max(50, int(self.cfg.think_ms))
        try:
            if self.cfg.time_fraction > 0 and self.my_seat is not None:
                sec = parse_clock((players[self.my_seat] or {}).get("clock", ""))
                if sec is not None:
                    ms = min(ms, max(80, int(sec * self.cfg.time_fraction * 1000)))
        except Exception:
            pass
        return ms

    def _maybe_move(self, state, players):
        pieces = state.get("pieces") or []
        if self.my_seat is None or len(pieces) < 2 or self.my_seat >= len(players):
            return
        status = (state.get("status") or "").lower()
        if state.get("start") or "waiting" in status or "select" in status \
                or "awaiting" in status:
            self._my_turn_flag = False
            return
        key = tuple(sorted((int(p["c"]), int(p["r"]), int(p["i"])) for p in pieces))
        if key == self.last_board_key:
            self._my_turn_flag = bool(players[self.my_seat].get("toMove"))
            return

        my_turn = bool(players[self.my_seat].get("toMove"))
        self._my_turn_flag = my_turn
        other = 1 - self.my_seat
        opp_turn = bool((players[other] or {}).get("toMove")) if other < len(players) else False

        # record the move that just happened (diff against the old board)
        new_board = board_from_pieces(pieces, self.my_color)
        if self.have_board:
            mv = describe_diff(self.board, new_board)
            if mv:
                self.moves.append(mv)
                self.moves = self.moves[-40:]
                log.info("move played: %s", mv)
        if my_turn:
            stm = self.my_color
        elif opp_turn:
            stm = "b" if self.my_color == "w" else "w"
        else:
            stm = "b" if self.board.side_to_move == "w" else "w"
        new_board.side_to_move = stm
        self.board = new_board
        self.have_board = True
        self.last_board_key = key
        if not my_turn or key == self.last_moved_key:
            return

        fen = new_board.get_fen()
        movetime = self._movetime(players)
        an = self.engine.analyse(fen, movetime, new_game=False)
        if not an.best:
            log.warning("engine returned no move")
            return
        sc, mt = score_to_white(fen, an.score, an.mate)
        self.last_eval = {"score": sc, "mate": mt, "depth": an.depth}
        uci = an.best[:4]
        try:
            frm = algebraic_to_square(uci[:2])
            to = algebraic_to_square(uci[2:4])
        except Exception:
            log.warning("bad engine move %r", an.best)
            return
        fr, fc = divmod(frm, 8)
        tr, tc = divmod(to, 8)
        if self.my_color == "w":
            s_cell = (fc, 7 - fr)
            d_cell = (tc, 7 - tr)
        else:
            s_cell = (7 - fc, fr)
            d_cell = (7 - tc, tr)
        log.info("playing %s  (eval %s, depth %s, %d ms)", an.best,
                 fmt_eval(sc, mt), an.depth, movetime)
        self.session.click_cell(state, s_cell[0], s_cell[1])
        time.sleep(0.12)
        self.session.click_cell(state, d_cell[0], d_cell[1])

        # Verify the move landed; retry a few times if the click missed.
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
            log.warning("move %s did not register (attempt %d)",
                        analysis.best, self._move_retries)
            if self._move_retries >= 3:
                self._move_retries = 0
                self.last_moved_key = key       # give up on this position
            else:
                self.last_moved_key = None      # retry on the next tick
        else:
            self._move_retries = 0
            self.last_moved_key = key


# ── entry point ──────────────────────────────────────────────────────
def setup_logging(level: str = "INFO"):
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S", stream=sys.stdout)


def main():
    cfg = load_config()
    setup_logging(cfg.log_level)
    if not cfg.table_id:
        log.error("TABLE_ID is not set (e.g. TABLE_ID=109)")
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
