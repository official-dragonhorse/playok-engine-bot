"""
Makruk (หมากรุกไทย) Board State Management
Handles Makruk-specific rules, FEN parsing, and move conversion.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Optional, List, Tuple, Dict
import re

# Makruk piece types (using Fairy-Stockfish convention)
# P = pawn (เบี้ย)
# N = knight (ม้า)
# S = silver/bishop (โคน) - moves like Shogi silver general  
# M = queen/met (เม็ด) - moves like ferz (one diagonal)
# R = rook (เรือ)
# K = king (ขุน)

PIECE_TYPES = {
    'P': 'pawn',
    'N': 'knight',
    'S': 'silver',  # bishop/khon
    'M': 'met',      # queen
    'R': 'rook',
    'K': 'king',
}

# Makruk starting position
# King อยู่ซ้ายของ Met เสมอจากมุมมองของผู้เล่นแต่ละฝั่ง
# White (ล่าง มองขึ้น): K@d1 (ซ้าย) M@e1 (ขวา)
# Black (บน มองลง): k@e8 (ซ้ายของดำ = h-side) m@d8 (ขวาของดำ = a-side)
STARTING_FEN = "rnsmksnr/8/pppppppp/8/8/PPPPPPPP/8/RNSKMSNR w - - 0 1"

# Board representation:
# Rank 1 = a1..h1 (White's back rank)
# Rank 8 = a8..h8 (Black's back rank)
# White pawns start on rank 3
# Black pawns start on rank 6

def square_to_algebraic(index: int) -> str:
    """Convert 0-63 index to algebraic notation (e.g., 0 -> 'a1')"""
    file_idx = index % 8
    rank_idx = index // 8
    return chr(ord('a') + file_idx) + str(rank_idx + 1)

def algebraic_to_square(alg: str) -> int:
    """Convert algebraic notation to 0-63 index (e.g., 'a1' -> 0)"""
    file_idx = ord(alg[0]) - ord('a')
    rank_idx = int(alg[1]) - 1
    return rank_idx * 8 + file_idx

def uci_to_algebraic(uci: str) -> Tuple[str, str]:
    """Convert UCI move (e.g., 'e2e4') to (from_sq, to_sq) algebraic"""
    return uci[0:2], uci[2:4]

def algebraic_to_uci(from_sq: str, to_sq: str, promotion: str = '') -> str:
    """Convert algebraic squares to UCI move"""
    return f"{from_sq}{to_sq}{promotion}"


@dataclass
class MakrukBoard:
    """Represents a Makruk board state with full rule support."""
    
    board: List[Optional[str]] = field(default_factory=lambda: [None] * 64)
    side_to_move: str = 'w'  # 'w' or 'b'
    move_count: int = 0
    halfmove_clock: int = 0
    counting_active: bool = False
    counting_number: int = 0
    counting_player: Optional[str] = None
    
    def __post_init__(self):
        if all(sq is None for sq in self.board):
            self.set_fen(STARTING_FEN)
    
    def copy(self) -> 'MakrukBoard':
        """Create a deep copy of the board."""
        return MakrukBoard(
            board=self.board.copy(),
            side_to_move=self.side_to_move,
            move_count=self.move_count,
            halfmove_clock=self.halfmove_clock,
            counting_active=self.counting_active,
            counting_number=self.counting_number,
            counting_player=self.counting_player,
        )
    
    def set_fen(self, fen: str):
        """Parse a FEN string and set the board position."""
        parts = fen.split()
        if len(parts) < 1:
            raise ValueError(f"Invalid FEN: {fen}")
        
        # Parse piece placement
        ranks = parts[0].split('/')
        if len(ranks) != 8:
            raise ValueError(f"FEN must have 8 ranks, got {len(ranks)}: {fen}")
        
        self.board = [None] * 64
        for rank_idx, rank_str in enumerate(ranks):
            file_idx = 0
            for ch in rank_str:
                if ch.isdigit():
                    file_idx += int(ch)
                else:
                    sq = (7 - rank_idx) * 8 + file_idx  # FEN rank 1 is our rank 7
                    self.board[sq] = ch
                    file_idx += 1
        
        # Active color
        self.side_to_move = parts[1] if len(parts) > 1 else 'w'
        
        # Halfmove clock
        self.halfmove_clock = int(parts[4]) if len(parts) > 4 else 0
        self.move_count = int(parts[5]) if len(parts) > 5 else 1
    
    def get_fen(self) -> str:
        """Generate FEN string for current position."""
        ranks = []
        for rank_idx in range(7, -1, -1):  # Rank 8 to 1
            rank_str = ""
            empty = 0
            for file_idx in range(8):
                sq = rank_idx * 8 + file_idx
                piece = self.board[sq]
                if piece is None:
                    empty += 1
                else:
                    if empty > 0:
                        rank_str += str(empty)
                        empty = 0
                    rank_str += piece
            if empty > 0:
                rank_str += str(empty)
            ranks.append(rank_str)
        
        fen = '/'.join(ranks)
        fen += f" {self.side_to_move} - - {self.halfmove_clock} {self.move_count}"
        return fen
    
    def get_piece_at(self, sq: int) -> Optional[str]:
        """Get piece at square index (0-63)."""
        if 0 <= sq < 64:
            return self.board[sq]
        return None
    
    def get_piece_at_algebraic(self, alg: str) -> Optional[str]:
        """Get piece at algebraic square (e.g., 'e4')."""
        return self.get_piece_at(algebraic_to_square(alg))
    
    def is_white_piece(self, sq: int) -> bool:
        """Check if square contains a white piece."""
        piece = self.board[sq]
        return piece is not None and piece.isupper()
    
    def is_black_piece(self, sq: int) -> bool:
        """Check if square contains a black piece."""
        piece = self.board[sq]
        return piece is not None and piece.islower()
    
    def is_empty(self, sq: int) -> bool:
        """Check if square is empty."""
        return self.board[sq] is None
    
    def _is_valid_sq(self, sq: int) -> bool:
        return 0 <= sq < 64
    
    def _get_sliding_moves(self, sq: int, directions: List[Tuple[int, int]], 
                           max_range: int = 7) -> List[int]:
        """Generate sliding moves (rook, etc.)."""
        moves = []
        rank, file = sq // 8, sq % 8
        for dr, df in directions:
            for step in range(1, max_range + 1):
                r, f = rank + dr * step, file + df * step
                if not (0 <= r < 8 and 0 <= f < 8):
                    break
                target = r * 8 + f
                if self.is_empty(target):
                    moves.append(target)
                else:
                    # Can capture opponent piece
                    if self.side_to_move == 'w' and self.is_black_piece(target):
                        moves.append(target)
                    elif self.side_to_move == 'b' and self.is_white_piece(target):
                        moves.append(target)
                    break
        return moves
    
    def _get_knight_moves(self, sq: int) -> List[int]:
        """Generate knight moves."""
        moves = []
        rank, file = sq // 8, sq % 8
        knight_offsets = [
            (-2, -1), (-2, 1), (-1, -2), (-1, 2),
            (1, -2), (1, 2), (2, -1), (2, 1),
        ]
        for dr, df in knight_offsets:
            r, f = rank + dr, file + df
            if 0 <= r < 8 and 0 <= f < 8:
                target = r * 8 + f
                if self.is_empty(target):
                    moves.append(target)
                elif self.side_to_move == 'w' and self.is_black_piece(target):
                    moves.append(target)
                elif self.side_to_move == 'b' and self.is_white_piece(target):
                    moves.append(target)
        return moves
    
    def _get_king_moves(self, sq: int) -> List[int]:
        """Generate king moves (1 step in any direction, no castling in Makruk)."""
        return self._get_sliding_moves(sq, [
            (-1, -1), (-1, 0), (-1, 1),
            (0, -1),           (0, 1),
            (1, -1),  (1, 0),  (1, 1),
        ], max_range=1)
    
    def _get_met_moves(self, sq: int) -> List[int]:
        """Generate Met (queen) moves - one square diagonally only."""
        return self._get_sliding_moves(sq, [
            (-1, -1), (-1, 1),
            (1, -1),  (1, 1),
        ], max_range=1)
    
    def _get_silver_moves(self, sq: int) -> List[int]:
        """Generate Silver/Khon (bishop) moves - one diagonal or one forward.
        
        For white: forward is increasing row (toward rank 8)
        For black: forward is decreasing row (toward rank 1)
        """
        if self.side_to_move == 'w':
            directions = [(1, -1), (1, 0), (1, 1), (-1, -1), (-1, 1)]
        else:
            directions = [(-1, -1), (-1, 0), (-1, 1), (1, -1), (1, 1)]
        return self._get_sliding_moves(sq, directions, max_range=1)
    
    def _get_pawn_moves(self, sq: int, piece: str) -> List[int]:
        """Generate pawn moves.
        
        Pawns move one square forward, capture one square diagonally forward.
        No double move, no en passant in Makruk.
        Promotion on the 6th rank (index 5) for white, rank 3 (index 2) for black.
        
        Board indices: row 0 = rank 1, row 7 = rank 8.
        White moves toward row 7 (direction +1).
        Black moves toward row 0 (direction -1).
        """
        moves = []
        rank, file = sq // 8, sq % 8
        
        is_white = piece.isupper()
        direction = 1 if is_white else -1  # White moves forward = increasing row
        promote_rank = 5 if is_white else 2  # row 5 (rank 6) for white, row 2 (rank 3) for black
        
        # Forward move
        forward_rank = rank + direction
        if 0 <= forward_rank < 8:
            target = forward_rank * 8 + file
            if self.is_empty(target):
                moves.append(target)
        
        # Diagonal captures
        for df in [-1, 1]:
            new_file = file + df
            if 0 <= new_file < 8:
                target = forward_rank * 8 + new_file
                if is_white and self.is_black_piece(target):
                    moves.append(target)
                elif not is_white and self.is_white_piece(target):
                    moves.append(target)
        
        return moves
    
    def get_pseudo_legal_moves(self, sq: int) -> List[int]:
        """Get pseudo-legal moves for the piece at square sq."""
        piece = self.board[sq]
        if piece is None:
            return []
        
        is_white = piece.isupper()
        if (is_white and self.side_to_move == 'b') or (not is_white and self.side_to_move == 'w'):
            return []
        
        piece_type = piece.upper()
        
        if piece_type == 'P':
            return self._get_pawn_moves(sq, piece)
        elif piece_type == 'N':
            return self._get_knight_moves(sq)
        elif piece_type == 'S':
            return self._get_silver_moves(sq)
        elif piece_type == 'M':
            return self._get_met_moves(sq)
        elif piece_type == 'R':
            return self._get_sliding_moves(sq, [
                (-1, 0), (1, 0), (0, -1), (0, 1),
            ])
        elif piece_type == 'K':
            return self._get_king_moves(sq)
        
        return []
    
    def is_legal_move(self, from_sq: int, to_sq: int) -> bool:
        """Check if a move is legal (doesn't leave own king in check)."""
        if to_sq not in self.get_pseudo_legal_moves(from_sq):
            return False
        
        # Make the move on a copy and check if king is in check
        new_board = self.copy()
        new_board._make_move_raw(from_sq, to_sq)
        return not new_board._is_in_check(self.side_to_move)
    
    def _make_move_raw(self, from_sq: int, to_sq: int):
        """Make a move without legality check, update side to move."""
        piece = self.board[from_sq]
        self.board[to_sq] = piece
        self.board[from_sq] = None
        
        # Promote pawns reaching the 6th rank
        is_white = piece.isupper() if piece else False
        if piece and piece.upper() == 'P':
            promote_rank = 5 if is_white else 2
            if to_sq // 8 == promote_rank:
                self.board[to_sq] = 'M' if is_white else 'm'
        
        self.side_to_move = 'b' if self.side_to_move == 'w' else 'w'
        self.move_count += 1
    
    def make_move(self, from_sq: int, to_sq: int) -> bool:
        """Make a legal move. Returns True if successful."""
        if not self.is_legal_move(from_sq, to_sq):
            return False
        self._make_move_raw(from_sq, to_sq)
        return True
    
    def make_uci_move(self, uci: str) -> bool:
        """Make a move from UCI notation."""
        from_sq = algebraic_to_square(uci[0:2])
        to_sq = algebraic_to_square(uci[2:4])
        return self.make_move(from_sq, to_sq)
    
    def _find_king(self, color: str) -> int:
        """Find the king square for given color."""
        king_piece = 'K' if color == 'w' else 'k'
        for sq in range(64):
            if self.board[sq] == king_piece:
                return sq
        return -1
    
    def _is_square_attacked(self, sq: int, by_color: str) -> bool:
        """Check if a square is attacked by pieces of given color."""
        original_side = self.side_to_move
        self.side_to_move = by_color
        
        for attacker_sq in range(64):
            piece = self.board[attacker_sq]
            if piece is None:
                continue
            is_white = piece.isupper()
            if (by_color == 'w' and not is_white) or (by_color == 'b' and is_white):
                continue
            if sq in self.get_pseudo_legal_moves(attacker_sq):
                self.side_to_move = original_side
                return True
        
        self.side_to_move = original_side
        return False
    
    def _is_in_check(self, color: str) -> bool:
        """Check if the given color's king is in check."""
        king_sq = self._find_king(color)
        if king_sq == -1:
            return False
        opponent = 'b' if color == 'w' else 'w'
        return self._is_square_attacked(king_sq, opponent)
    
    def get_all_legal_moves(self) -> List[Tuple[int, int]]:
        """Get all legal moves for the current side."""
        moves = []
        for sq in range(64):
            piece = self.board[sq]
            if piece is None:
                continue
            is_white = piece.isupper()
            if (self.side_to_move == 'w' and not is_white) or (self.side_to_move == 'b' and is_white):
                continue
            for target in self.get_pseudo_legal_moves(sq):
                if self.is_legal_move(sq, target):
                    moves.append((sq, target))
        return moves
    
    def is_checkmate(self) -> bool:
        """Check if current side is checkmated."""
        return len(self.get_all_legal_moves()) == 0 and self._is_in_check(self.side_to_move)
    
    def is_stalemate(self) -> bool:
        """Check if current side is stalemated (draw in Makruk)."""
        return len(self.get_all_legal_moves()) == 0 and not self._is_in_check(self.side_to_move)
    
    def get_counting_number(self) -> int:
        """Calculate the counting number based on remaining pieces (Makruk counting rules)."""
        piece_counts = {
            'R': 0, 'S': 0, 'N': 0, 'M': 0,
        }
        
        for sq in range(64):
            piece = self.board[sq]
            if piece is None:
                continue
            ptype = piece.upper()
            if ptype in piece_counts:
                piece_counts[ptype] += 1
        
        # Makruk counting rules:
        if piece_counts['R'] >= 2:
            return 8
        elif piece_counts['R'] == 1:
            return 16
        elif piece_counts['S'] >= 2:
            return 22
        elif piece_counts['S'] == 1:
            return 44
        elif piece_counts['N'] >= 2:
            return 32
        elif piece_counts['N'] == 1:
            return 64
        else:
            return 64
    
    def print_board(self):
        """Print the board to console for debugging."""
        print("  +------------------------+")
        for rank_idx in range(7, -1, -1):
            row = f"{rank_idx + 1} |"
            for file_idx in range(8):
                sq = rank_idx * 8 + file_idx
                piece = self.board[sq]
                row += f" {piece if piece else '.'} "
            row += "|"
            print(row)
        print("  +------------------------+")
        print("    a  b  c  d  e  f  g  h")
        print(f"  Side to move: {self.side_to_move}")