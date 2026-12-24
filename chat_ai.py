"""Chat brain: intent detection, game context for the LLM, DeepSeek client."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import List, Optional

import requests

from makruk_state import MakrukBoard

log = logging.getLogger("chat")

PIECE_TH = {"K": "ขุน", "M": "เม็ด", "S": "โคน", "N": "ม้า", "R": "เรือ", "P": "เบี้ย"}
PIECE_EN = {"K": "King", "M": "Met", "S": "Khon", "N": "Knight", "R": "Rook", "P": "Pawn"}

_CREATOR_RE = re.compile(
    r"(ใคร(สร้าง|ทำ|เขียน|พัฒนา|เป็นเจ้าของ|คิด)|ผู้สร้าง|เจ้าของบอท|ใครคือคนทำ|"
    r"who\s+(made|created|built|developed|programmed|wrote)\s+(you|this|the\s+bot)|"
    r"who\s+is\s+(the\s+)?(author|creator|developer|owner)|your\s+(creator|author|developer)|"
    r"created\s+by|made\s+by|built\s+by)", re.I)

_HINT_RE = re.compile(
    r"(ใบ้|คำใบ้|แนะนำ|ควรเดิน|เดินอะไร|เดินยังไง|เดินไหน|ตาต่อไป|ตาหน้า|ทีเด็ด|ช่วยดู|"
    r"\bhint\b|\bsuggest\w*\b|what\s+(move|should\s+i\s+play|to\s+play|do\s+i\s+play)|"
    r"next\s+move|best\s+move|\bidea\b|any\s+move|which\s+move)", re.I)

_EVAL_RE = re.compile(
    r"(สถานการณ์|ประเมิน|วิเคราะห์|ใครได้เปรียบ|ใครเสียเปรียบ|ใครนำ|ใครชนะ|เป็นไงบ้าง|"
    r"เกมเป็นยังไง|ตำแหน่งนี้|ได้เปรียบไหม|เสียเปรียบไหม|\beval\b|evaluation|assessment|"
    r"advantage|who\s+is\s+(better|winning|ahead)|how\s+is\s+(the\s+)?(position|game)|"
    r"position\s+is|score|winning|better\s+now)", re.I)

_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")


def is_thai(text: str) -> bool:
    return bool(_THAI_RE.search(text or ""))


def classify(text: str) -> str:
    """Return "creator" | "hint" | "eval" | "chat"."""
    if _CREATOR_RE.search(text or ""):
        return "creator"
    if _HINT_RE.search(text or ""):
        return "hint"
    if _EVAL_RE.search(text or ""):
        return "eval"
    return "chat"


@dataclass
class GameContext:
    fen: str = ""
    my_color: str = "w"
    moves: List[str] = field(default_factory=list)       # readable recent moves
    eval_score: Optional[int] = None                     # white POV cp
    eval_mate: Optional[int] = None                      # white POV mate in N
    eval_depth: int = 0
    bestline: List[str] = field(default_factory=list)    # human readable
    bestline_uci: List[str] = field(default_factory=list)
    my_clock: str = ""
    opp_clock: str = ""


def score_to_white(fen: str, score: Optional[int], mate: Optional[int]):
    """Engine scores are from the side-to-move POV; convert to White POV."""
    try:
        stm = fen.split()[1] if fen and len(fen.split()) > 1 else "w"
    except Exception:
        stm = "w"
    sign = 1 if stm == "w" else -1
    if mate is not None:
        return None, sign * mate
    if score is not None:
        return sign * score, None
    return None, None


def fmt_eval(score: Optional[int], mate: Optional[int]) -> str:
    if mate is not None:
        side = "White" if mate > 0 else "Black"
        return f"#{abs(mate)} (mate in {abs(mate)} for {side})"
    if score is None:
        return "unknown"
    if abs(score) < 15:
        return f"{score / 100.0:+.2f} (roughly equal)"
    side = "White" if score > 0 else "Black"
    adv = "better" if abs(score) >= 100 else "slightly better"
    return f"{score / 100.0:+.2f} ({side} {adv})"


def describe_pv(fen: str, pv: List[str], lang: str = "th", limit: int = 3) -> List[str]:
    """Turn UCI moves (from the position ``fen``) into human readable moves."""
    try:
        board = MakrukBoard()
        board.set_fen(fen)
    except Exception:
        return []
    names = PIECE_TH if lang == "th" else PIECE_EN
    out: List[str] = []
    for u in pv[:limit]:
        mv = u[:4]
        if len(mv) < 4:
            break
        try:
            from makruk_state import algebraic_to_square
            frm = algebraic_to_square(mv[:2])
            to = algebraic_to_square(mv[2:4])
            piece = board.board[frm]
            name = names.get((piece or "P").upper(), "?")
            arrow = "→" if lang == "th" else "->"
            out.append(f"{name} {mv[:2]}{arrow}{mv[2:4]}")
            if not board.make_move(frm, to):
                break
        except Exception:
            break
    return out


def build_user_content(sender: str, text: str, kind: str, ctx: GameContext,
                       history: List[str] = None) -> str:
    lang = "th" if is_thai(text) else "en"
    lines = [f"[PLAYER] {sender}: {text}"]
    if history:
        lines.append("[RECENT CHAT] " + " | ".join(history[-5:]))
    if ctx.fen:
        lines.append(f"[POSITION] FEN: {ctx.fen}")
        lines.append(
            f"You (the bot) play {'White' if ctx.my_color == 'w' else 'Black'}. "
            f"Your clock: {ctx.my_clock or '?'}  Opponent clock: {ctx.opp_clock or '?'}")
        if ctx.moves:
            lines.append("Recent moves: " + ", ".join(ctx.moves[-8:]))
    if kind in ("hint", "eval") and (ctx.eval_score is not None or ctx.eval_mate is not None):
        lines.append(f"[EVAL] White POV: {fmt_eval(ctx.eval_score, ctx.eval_mate)}"
                     f" (depth {ctx.eval_depth})")
    elif ctx.eval_score is not None or ctx.eval_mate is not None:
        lines.append(f"[LAST EVAL] White POV: {fmt_eval(ctx.eval_score, ctx.eval_mate)}")
    if kind == "hint" and ctx.bestline:
        bl = " ".join(f"{i+1}) {m}" for i, m in enumerate(ctx.bestline))
        lines.append(f"[BESTLINE] {bl}   (UCI: {' '.join(ctx.bestline_uci)})")
        lines.append("[TASK] The player wants a hint. Recommend the FIRST move of "
                     "[BESTLINE] in simple natural language (piece and squares). "
                     f"Answer in {'Thai' if lang == 'th' else 'English'}.")
    elif kind == "eval":
        lines.append("[TASK] The player asks about the current situation. Explain "
                     "who is better using the [EVAL] score, briefly and naturally, "
                     f"in {'Thai' if lang == 'th' else 'English'}.")
    else:
        lines.append("[TASK] Reply naturally and briefly in "
                     f"{'Thai' if lang == 'th' else 'English'}.")
    return "\n".join(lines)


def call_deepseek(cfg, system_prompt: str, user_content: str,
                  timeout: Optional[float] = None) -> Optional[str]:
    """Call the DeepSeek chat completions API and return the reply text."""
    if not cfg.deepseek_api_key:
        log.warning("DEEPSEEK_API_KEY is not set — cannot answer chat")
        return None
    url = cfg.deepseek_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.deepseek_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": cfg.deepseek_temperature,
        "max_tokens": cfg.deepseek_max_tokens,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {cfg.deepseek_api_key}",
               "Content-Type": "application/json"}
    try:
        r = requests.post(url, json=payload, headers=headers,
                          timeout=timeout or cfg.deepseek_timeout)
        if r.status_code != 200:
            log.warning("DeepSeek HTTP %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
        return (text or "").strip() or None
    except Exception as e:
        log.warning("DeepSeek request failed: %s", e)
        return None
