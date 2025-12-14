import os
import re
import json
import time
import queue
import threading
import platform
from dataclasses import dataclass, asdict, field
from typing import Optional, Dict, Any, List, Tuple

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import chess  # pip install python-chess

try:
    import pyperclip  # pip install pyperclip
    HAS_CLIP = True
except Exception:
    HAS_CLIP = False

# Optional Windows beep
HAS_WINSOUND = False
if platform.system().lower() == "windows":
    try:
        import winsound
        HAS_WINSOUND = True
    except Exception:
        HAS_WINSOUND = False


APP_NAME = "P99 Chess (Log-Reader)"
SAVE_DIR = os.path.join(os.path.expanduser("~"), ".p99_chess_gui")
GAMES_DIR = os.path.join(SAVE_DIR, "games")
SETTINGS_PATH = os.path.join(SAVE_DIR, "settings.json")

NUDGE_COOLDOWN_SEC = 5 * 60
POLL_SLEEP_SEC = 0.25

# Incoming tell:
# [Sat Dec 13 12:34:56 2025] Bob tells you, '...'
TELL_IN_RE = re.compile(
    r".*\]\s+(?P<name>[^ ]+)\s+tells\s+you,\s+'(?P<msg>.*)'\s*$",
    re.IGNORECASE
)

# Outgoing tell:
# [Sat Dec 13 12:34:56 2025] You tell Bob, '...'
TELL_OUT_RE = re.compile(
    r".*\]\s+You\s+tell\s+(?P<name>[^,]+),\s+'(?P<msg>.*)'\s*$",
    re.IGNORECASE
)


def ensure_dirs():
    os.makedirs(GAMES_DIR, exist_ok=True)


def now_ts() -> float:
    return time.time()


def safe_write_json(path: str, obj: Any):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def safe_read_json(path: str, default: Any):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def color_to_bool(c: str) -> Optional[bool]:
    c = (c or "").strip().lower()
    if c in ("w", "white"):
        return chess.WHITE
    if c in ("b", "black"):
        return chess.BLACK
    return None


def bool_to_color(b: bool) -> str:
    return "white" if b == chess.WHITE else "black"


def fmt_dur(seconds: float) -> str:
    s = int(max(0, seconds))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def piece_unicode(piece: chess.Piece) -> str:
    table = {
        "P": "♙", "N": "♘", "B": "♗", "R": "♖", "Q": "♕", "K": "♔",
        "p": "♟", "n": "♞", "b": "♝", "r": "♜", "q": "♛", "k": "♚",
    }
    return table.get(piece.symbol(), piece.symbol())


def tab_badge(state: str, is_my_turn: bool, pending_out: bool) -> str:
    if state == "PENDING":
        return "⏳"
    if state == "FINISHED":
        return "🏁"
    if pending_out:
        return "✉️"
    return "🟢" if is_my_turn else "⚪"


@dataclass
class MoveRecord:
    san: str
    uci: str
    ts: float
    by: str  # "white" or "black"


@dataclass
class GameSession:
    game_id: str
    opponent: str
    my_color: Optional[bool] = None
    state: str = "PENDING"  # PENDING | ACTIVE | FINISHED
    fen: str = chess.STARTING_FEN
    moves: List[Dict[str, Any]] = field(default_factory=list)  # list[MoveRecord as dict]
    created_at: float = field(default_factory=now_ts)
    last_nudge_at: float = 0.0
    result: str = ""
    pending_outgoing: Dict[str, Any] = field(default_factory=dict)  # e.g. {"type":"move","uci":"e2e4","ts":...}

    def board(self) -> chess.Board:
        return chess.Board(self.fen)

    def is_my_turn(self) -> bool:
        if self.state != "ACTIVE" or self.my_color is None:
            return False
        b = self.board()
        return b.turn == self.my_color

    def has_pending_outgoing(self) -> bool:
        return bool(self.pending_outgoing)

    def save_path(self) -> str:
        return os.path.join(GAMES_DIR, f"{self.game_id}.json")

    def persist(self):
        safe_write_json(self.save_path(), asdict(self))

    @staticmethod
    def load(path: str) -> "GameSession":
        data = safe_read_json(path, None)
        if not data:
            raise ValueError("Bad game file")
        return GameSession(**data)


class LogTailer(threading.Thread):
    def __init__(self, log_path: str, out_q: "queue.Queue[dict]"):
        super().__init__(daemon=True)
        self.log_path = log_path
        self.out_q = out_q
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set() and not os.path.exists(self.log_path):
            time.sleep(0.5)

        if self._stop.is_set():
            return

        try:
            with open(self.log_path, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(0, os.SEEK_END)
                while not self._stop.is_set():
                    line = f.readline()
                    if not line:
                        time.sleep(POLL_SLEEP_SEC)
                        continue
                    s = line.strip()

                    mi = TELL_IN_RE.match(s)
                    if mi:
                        self.out_q.put({
                            "type": "tell",
                            "dir": "in",
                            "peer": mi.group("name").strip(),
                            "msg": mi.group("msg").strip(),
                            "raw": s
                        })
                        continue

                    mo = TELL_OUT_RE.match(s)
                    if mo:
                        self.out_q.put({
                            "type": "tell",
                            "dir": "out",
                            "peer": mo.group("name").strip(),
                            "msg": mo.group("msg").strip(),
                            "raw": s
                        })
                        continue
        except Exception as e:
            self.out_q.put({"type": "error", "error": str(e)})


class BoardWidget(tk.Canvas):
    """
    Drag-drop board with legal move highlighting.
    flip=False => White at bottom. flip=True => Black at bottom.
    """
    def __init__(self, parent, on_pick_move_callback, square_px=56):
        super().__init__(parent, width=square_px * 8, height=square_px * 8, highlightthickness=0)
        self.square_px = square_px
        self.on_pick_move_callback = on_pick_move_callback

        self._board = chess.Board()
        self.flip = False

        self.drag_from_sq: Optional[int] = None
        self.drag_piece: Optional[chess.Piece] = None
        self.drag_text_id: Optional[int] = None
        self.legal_to_sqs: List[int] = []

        self.bind("<Button-1>", self._on_down)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_up)

    def set_board(self, board: chess.Board, flip: bool):
        self._board = board
        self.flip = flip
        self._clear_drag()
        self._redraw()

    def _clear_drag(self):
        self.drag_from_sq = None
        self.drag_piece = None
        self.legal_to_sqs = []
        if self.drag_text_id is not None:
            try:
                self.delete(self.drag_text_id)
            except Exception:
                pass
        self.drag_text_id = None

    def _xy_to_square(self, x: int, y: int) -> Optional[int]:
        f = x // self.square_px
        r = y // self.square_px
        if not (0 <= f <= 7 and 0 <= r <= 7):
            return None

        if not self.flip:
            file_ = f
            rank_ = 7 - r
        else:
            file_ = 7 - f
            rank_ = r

        return chess.square(file_, rank_)

    def _square_to_xy_center(self, sq: int) -> Tuple[int, int]:
        file_ = chess.square_file(sq)
        rank_ = chess.square_rank(sq)

        if not self.flip:
            f = file_
            r = 7 - rank_
        else:
            f = 7 - file_
            r = rank_

        cx = f * self.square_px + self.square_px // 2
        cy = r * self.square_px + self.square_px // 2
        return cx, cy

    def _legal_moves_from(self, from_sq: int) -> List[chess.Move]:
        out = []
        for mv in self._board.legal_moves:
            if mv.from_square == from_sq:
                out.append(mv)
        return out

    def _on_down(self, evt):
        sq = self._xy_to_square(evt.x, evt.y)
        if sq is None:
            return
        piece = self._board.piece_at(sq)
        if not piece:
            return

        self.drag_from_sq = sq
        self.drag_piece = piece
        self.legal_to_sqs = [mv.to_square for mv in self._legal_moves_from(sq)]
        self._redraw()

        glyph = piece_unicode(piece)
        self.drag_text_id = self.create_text(
            evt.x, evt.y,
            text=glyph,
            font=("Segoe UI Symbol", int(self.square_px * 0.7)),
            fill="#111"
        )

    def _on_drag(self, evt):
        if self.drag_text_id is None:
            return
        self.coords(self.drag_text_id, evt.x, evt.y)

    def _on_up(self, evt):
        if self.drag_from_sq is None:
            return

        to_sq = self._xy_to_square(evt.x, evt.y)
        from_sq = self.drag_from_sq

        self._clear_drag()
        self._redraw()

        if to_sq is None:
            return

        self.on_pick_move_callback(from_sq, to_sq)

    def _redraw(self):
        self.delete("all")

        light = "#EEEED2"
        dark = "#769656"
        dot = "#2b2b2b"
        cap = "#b00020"

        for r in range(8):
            for f in range(8):
                x0 = f * self.square_px
                y0 = r * self.square_px
                x1 = x0 + self.square_px
                y1 = y0 + self.square_px
                base = light if (r + f) % 2 == 0 else dark
                self.create_rectangle(x0, y0, x1, y1, fill=base, outline=base)

        for sq in self.legal_to_sqs:
            cx, cy = self._square_to_xy_center(sq)
            is_capture = self._board.piece_at(sq) is not None
            if is_capture:
                self.create_oval(
                    cx - self.square_px * 0.35, cy - self.square_px * 0.35,
                    cx + self.square_px * 0.35, cy + self.square_px * 0.35,
                    outline=cap, width=3
                )
            else:
                self.create_oval(
                    cx - 7, cy - 7,
                    cx + 7, cy + 7,
                    fill=dot, outline=dot
                )

        for sq in chess.SQUARES:
            piece = self._board.piece_at(sq)
            if not piece:
                continue
            if self.drag_from_sq == sq and self.drag_text_id is not None:
                continue
            cx, cy = self._square_to_xy_center(sq)
            self.create_text(
                cx, cy,
                text=piece_unicode(piece),
                font=("Segoe UI Symbol", int(self.square_px * 0.6)),
                fill="#111"
            )

        for f in range(8):
            label = chr(ord("a") + f) if not self.flip else chr(ord("h") - f)
            self.create_text(
                f * self.square_px + 10, 8 * self.square_px - 10,
                text=label, font=("Arial", 9), fill="#222"
            )
        for r in range(8):
            label = str(8 - r) if not self.flip else str(1 + r)
            self.create_text(
                10, r * self.square_px + 10,
                text=label, font=("Arial", 9), fill="#222"
            )


class InvitesTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app

        ttk.Label(self, text="Invites inbox", font=("Arial", 11, "bold")).pack(anchor="w", padx=8, pady=(8, 4))
        ttk.Label(self, text="(Invites from blocked users are ignored.)").pack(anchor="w", padx=8, pady=(0, 8))

        cols = ("from", "game_id", "their_color", "received")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=14)
        for c, w in [("from", 160), ("game_id", 130), ("their_color", 90), ("received", 160)]:
            self.tree.heading(c, text=c)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        btns = ttk.Frame(self)
        btns.pack(fill=tk.X, padx=8, pady=(0, 8))

        ttk.Button(btns, text="Copy ACCEPT tell", command=self.copy_accept).pack(side=tk.LEFT)
        ttk.Button(btns, text="Copy DENY tell", command=self.copy_deny).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="Block sender", command=self.block_sender).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="Open/Create game tab", command=self.open_game).pack(side=tk.LEFT, padx=6)

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for inv in sorted(self.app.invites.values(), key=lambda x: x["ts"], reverse=True):
            self.tree.insert("", tk.END, values=(
                inv["from"], inv["game_id"], inv["their_color"],
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(inv["ts"]))
            ))

    def _sel(self) -> Optional[Dict[str, Any]]:
        item = self.tree.selection()
        if not item:
            return None
        vals = self.tree.item(item[0], "values")
        if not vals:
            return None
        frm, gid, their_color, _ = vals
        return {"from": frm, "game_id": gid, "their_color": their_color}

    def copy_accept(self):
        s = self._sel()
        if not s:
            return
        self.app.copy_outgoing(f"/tell {s['from']} !chess accept {s['game_id']}")

    def copy_deny(self):
        s = self._sel()
        if not s:
            return
        self.app.copy_outgoing(f"/tell {s['from']} !chess deny {s['game_id']}")

    def block_sender(self):
        s = self._sel()
        if not s:
            return
        self.app.add_blocked_user(s["from"])
        self.app.invites = {k: v for k, v in self.app.invites.items() if v["from"].lower() != s["from"].lower()}
        self.refresh()

    def open_game(self):
        s = self._sel()
        if not s:
            return
        inv = self.app.invites.get(s["game_id"])
        if not inv:
            return
        their_color = color_to_bool(inv["their_color"])
        if their_color is None:
            return
        my_color = (not their_color)

        sess = self.app.sessions.get(inv["game_id"])
        if not sess:
            sess = GameSession(game_id=inv["game_id"], opponent=inv["from"], my_color=my_color, state="PENDING")
            self.app.sessions[sess.game_id] = sess
        else:
            sess.opponent = inv["from"]
            sess.my_color = my_color
            sess.state = "PENDING"
        sess.persist()

        self.app.ensure_game_tab(sess.game_id)
        self.app.refresh_all()


class HelpTab(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent)
        ttk.Label(self, text="Help / Readme", font=("Arial", 11, "bold")).pack(anchor="w", padx=8, pady=(8, 4))

        self.text = tk.Text(self, wrap="word", height=20)
        self.text.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        help_txt = (
            "What this app does:\n"
            "  • Reads your EverQuest log files for tells (incoming and your outgoing tells).\n"
            "  • Tracks chess games in separate tabs by game_id.\n"
            "  • Generates /tell commands you paste into EQ manually (no automation).\n\n"
            "Enable logging:\n"
            "  • In game, type: /log on\n"
            "  • Your log files are typically under your EQ install folder in a Logs/ or Logfiles/ directory.\n\n"
            "Selecting the right character log:\n"
            "  • In Settings, set your Logs folder.\n"
            "  • Then choose the Active character log (eqlog_*.txt) from the dropdown.\n\n"
            "Enable pasting into EQ chat (so you can paste the generated /tell):\n"
            "  • Open Options (often Alt+O)\n"
            "  • Go to Keys → UI\n"
            "  • Bind 'Paste' (many players use Ctrl+V)\n\n"
            "Chess tell protocol:\n"
            "  • !chess invite <game_id> <white|black>\n"
            "  • !chess accept <game_id>\n"
            "  • !chess deny <game_id>\n"
            "  • !chess move <game_id> e2e4   (UCI)\n"
            "  • !chess nudge <game_id>\n"
            "  • !chess forfeit <game_id>\n\n"
            "PGN:\n"
            "  • PGN = Portable Game Notation (a standard text format for saving chess games).\n"
        )
        self.text.insert("1.0", help_txt)
        self.text.configure(state="disabled")


class SettingsTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app

        ttk.Label(self, text="Settings", font=("Arial", 11, "bold")).grid(row=0, column=0, sticky="w", padx=8, pady=(8, 4))

        # Logs folder + active log file
        lf = ttk.LabelFrame(self, text="Logs")
        lf.grid(row=1, column=0, sticky="ew", padx=8, pady=8)
        lf.columnconfigure(1, weight=1)

        ttk.Label(lf, text="Logs folder:").grid(row=0, column=0, sticky="w", padx=6, pady=6)
        self.log_dir_var = tk.StringVar(value=self.app.settings.get("log_dir", ""))
        ttk.Entry(lf, textvariable=self.log_dir_var).grid(row=0, column=1, sticky="ew", padx=6, pady=6)
        ttk.Button(lf, text="Browse...", command=self.browse_log_dir).grid(row=0, column=2, sticky="e", padx=6, pady=6)
        ttk.Button(lf, text="Save", command=self.save_log_dir).grid(row=0, column=3, sticky="e", padx=6, pady=6)

        ttk.Label(lf, text="Active character log:").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        self.active_log_var = tk.StringVar(value=self.app.settings.get("active_log_file", ""))

        self.active_combo = ttk.Combobox(lf, state="readonly", textvariable=self.active_log_var, width=44)
        self.active_combo.grid(row=1, column=1, sticky="w", padx=6, pady=6)

        ttk.Button(lf, text="Refresh list", command=self.refresh_log_list).grid(row=1, column=2, sticky="e", padx=6, pady=6)
        ttk.Button(lf, text="Use selected", command=self.use_selected_log).grid(row=1, column=3, sticky="e", padx=6, pady=6)

        self.refresh_log_list()

        # Sound
        sf = ttk.LabelFrame(self, text="Turn notification sound")
        sf.grid(row=2, column=0, sticky="ew", padx=8, pady=8)
        sf.columnconfigure(1, weight=1)

        self.sound_enabled = tk.BooleanVar(value=bool(self.app.settings.get("sound_enabled", True)))
        ttk.Checkbutton(sf, text="Enable sound when it becomes your turn", variable=self.sound_enabled).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=6, pady=6
        )

        ttk.Label(sf, text="Sound type:").grid(row=1, column=0, sticky="w", padx=6, pady=6)
        self.sound_type = tk.StringVar(value=self.app.settings.get("sound_type", "bell"))
        ttk.Combobox(sf, values=["bell", "beep"], state="readonly", textvariable=self.sound_type, width=10).grid(
            row=1, column=1, sticky="w", padx=6, pady=6
        )

        ttk.Label(sf, text="Beep freq (Hz):").grid(row=2, column=0, sticky="w", padx=6, pady=6)
        self.beep_freq = tk.IntVar(value=int(self.app.settings.get("beep_freq", 900)))
        ttk.Entry(sf, textvariable=self.beep_freq, width=10).grid(row=2, column=1, sticky="w", padx=6, pady=6)

        ttk.Label(sf, text="Beep duration (ms):").grid(row=3, column=0, sticky="w", padx=6, pady=6)
        self.beep_ms = tk.IntVar(value=int(self.app.settings.get("beep_ms", 180)))
        ttk.Entry(sf, textvariable=self.beep_ms, width=10).grid(row=3, column=1, sticky="w", padx=6, pady=6)

        ttk.Button(sf, text="Save sound settings", command=self.save_sound).grid(row=4, column=0, sticky="w", padx=6, pady=8)
        ttk.Button(sf, text="Test sound", command=self.test_sound).grid(row=4, column=1, sticky="w", padx=6, pady=8)

        ttk.Label(sf, text="Note: 'bell' volume is controlled by your OS/app settings.").grid(row=5, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))

        # Block list
        bf = ttk.LabelFrame(self, text="Blocked users (invites ignored)")
        bf.grid(row=3, column=0, sticky="nsew", padx=8, pady=8)
        bf.columnconfigure(0, weight=1)
        bf.rowconfigure(1, weight=1)

        self.block_entry = ttk.Entry(bf)
        self.block_entry.grid(row=0, column=0, sticky="ew", padx=6, pady=6)

        btnrow = ttk.Frame(bf)
        btnrow.grid(row=0, column=1, sticky="e", padx=6, pady=6)
        ttk.Button(btnrow, text="Add", command=self.add_block).pack(side=tk.LEFT)
        ttk.Button(btnrow, text="Remove selected", command=self.remove_block).pack(side=tk.LEFT, padx=6)

        self.block_list = tk.Listbox(bf, height=8)
        self.block_list.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=6, pady=6)

        self.refresh_blocks()

        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)

    def browse_log_dir(self):
        p = filedialog.askdirectory(title="Select EverQuest Logs folder")
        if p:
            self.log_dir_var.set(p)

    def save_log_dir(self):
        self.app.settings["log_dir"] = self.log_dir_var.get().strip()
        self.app.save_settings()
        self.refresh_log_list()
        messagebox.showinfo(APP_NAME, "Saved logs folder.")

    def refresh_log_list(self):
        files = self.app.scan_log_files()
        self.active_combo["values"] = files
        cur = (self.active_log_var.get() or "").strip()
        if cur and cur in files:
            self.active_combo.set(cur)
        elif files:
            self.active_combo.set(files[0])
            self.active_log_var.set(files[0])
        else:
            self.active_combo.set("")
            self.active_log_var.set("")

    def use_selected_log(self):
        fn = (self.active_log_var.get() or "").strip()
        if not fn:
            messagebox.showwarning(APP_NAME, "No character log selected.")
            return
        self.app.set_active_log_file(fn)
        self.app.restart_reader_if_running()
        messagebox.showinfo(APP_NAME, f"Active log set to:\n{fn}")

    def refresh_blocks(self):
        self.block_list.delete(0, tk.END)
        for u in sorted(set(self.app.settings.get("blocked_users", [])), key=str.lower):
            self.block_list.insert(tk.END, u)

    def save_sound(self):
        self.app.settings["sound_enabled"] = bool(self.sound_enabled.get())
        self.app.settings["sound_type"] = self.sound_type.get()
        self.app.settings["beep_freq"] = int(self.beep_freq.get())
        self.app.settings["beep_ms"] = int(self.beep_ms.get())
        self.app.save_settings()
        messagebox.showinfo(APP_NAME, "Saved sound settings.")

    def test_sound(self):
        self.app.play_turn_sound()

    def add_block(self):
        name = self.block_entry.get().strip()
        if not name:
            return
        self.app.add_blocked_user(name)
        self.block_entry.delete(0, tk.END)
        self.refresh_blocks()
        self.app.invites_tab.refresh()

    def remove_block(self):
        sel = self.block_list.curselection()
        if not sel:
            return
        name = self.block_list.get(sel[0])
        self.app.remove_blocked_user(name)
        self.refresh_blocks()
        self.app.invites_tab.refresh()


class GameTab(ttk.Frame):
    def __init__(self, parent, app, session: GameSession):
        super().__init__(parent)
        self.app = app
        self.session = session

        self.pending_move_uci: Optional[str] = None

        self.columnconfigure(0, weight=0)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        left = ttk.Frame(self)
        left.grid(row=0, column=0, sticky="ns", padx=8, pady=8)

        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="nsew", padx=8, pady=8)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(4, weight=1)

        self.board_widget = BoardWidget(right, self._on_pick_move, square_px=56)
        self.board_widget.grid(row=0, column=0, sticky="nw")

        self.status_var = tk.StringVar()
        ttk.Label(right, textvariable=self.status_var, font=("Arial", 11, "bold")).grid(
            row=1, column=0, sticky="w", pady=(8, 4)
        )

        self.confirm_frame = ttk.Frame(right)
        self.confirm_frame.grid(row=2, column=0, sticky="ew", pady=(2, 10))
        self.confirm_label = ttk.Label(self.confirm_frame, text="")
        self.confirm_label.pack(side=tk.LEFT)

        ttk.Button(self.confirm_frame, text="Confirm (copy MOVE tell)", command=self.confirm_move).pack(side=tk.LEFT, padx=8)
        ttk.Button(self.confirm_frame, text="Cancel", command=self.cancel_move).pack(side=tk.LEFT)

        self.moves = tk.Listbox(right, height=18)
        self.moves.grid(row=4, column=0, sticky="nsew")
        scr = ttk.Scrollbar(right, command=self.moves.yview)
        self.moves.configure(yscrollcommand=scr.set)
        scr.grid(row=4, column=1, sticky="ns")

        ttk.Label(left, text=f"Game ID: {session.game_id}").grid(row=0, column=0, sticky="w")
        ttk.Label(left, text=f"Opponent: {session.opponent}").grid(row=1, column=0, sticky="w")

        self.color_var = tk.StringVar()
        ttk.Label(left, textvariable=self.color_var).grid(row=2, column=0, sticky="w")

        ttk.Separator(left).grid(row=3, column=0, sticky="ew", pady=8)

        ttk.Button(left, text="Copy NUDGE tell", command=self.copy_nudge).grid(row=4, column=0, sticky="ew")
        ttk.Button(left, text="Copy FORFEIT tell", command=self.copy_forfeit).grid(row=5, column=0, sticky="ew", pady=(6, 0))

        ttk.Separator(left).grid(row=6, column=0, sticky="ew", pady=10)

        self.pending_frame = ttk.LabelFrame(left, text="Pending invite actions")
        self.pending_frame.grid(row=7, column=0, sticky="ew")

        ttk.Button(self.pending_frame, text="Copy ACCEPT tell", command=self.copy_accept).grid(row=0, column=0, sticky="ew", padx=6, pady=6)
        ttk.Button(self.pending_frame, text="Copy DENY tell", command=self.copy_deny).grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 6))

        ttk.Separator(left).grid(row=8, column=0, sticky="ew", pady=10)

        ttk.Button(left, text="Export PGN (copy)", command=self.export_pgn_copy).grid(row=9, column=0, sticky="ew")
        ttk.Button(left, text="Save PGN to file...", command=self.export_pgn_file).grid(row=10, column=0, sticky="ew", pady=(6, 0))

        ttk.Separator(left).grid(row=11, column=0, sticky="ew", pady=10)
        ttk.Button(left, text="Close tab (keeps save)", command=self.close_tab).grid(row=12, column=0, sticky="ew")

        self.refresh()

    def close_tab(self):
        self.app.close_game_tab(self.session.game_id)

    def _make_tell(self, msg: str) -> str:
        return f"/tell {self.session.opponent} {msg}"

    def refresh(self):
        b = self.session.board()
        flip = (self.session.my_color == chess.BLACK)
        self.board_widget.set_board(b, flip=flip)

        if self.pending_move_uci:
            self.confirm_label.configure(text=f"Selected move: {self.pending_move_uci}")
            self.confirm_frame.grid()
        else:
            self.confirm_frame.grid_remove()

        self.moves.delete(0, tk.END)
        move_dicts = self.session.moves or []
        prev_ts = self.session.created_at
        for i, md in enumerate(move_dicts, start=1):
            ts = float(md.get("ts", prev_ts))
            by = md.get("by", "?")
            san = md.get("san", "?")
            dt = ts - prev_ts
            prev_ts = ts
            self.moves.insert(tk.END, f"{i:02d}. {san}   ({by}, {fmt_dur(dt)})")

        myc = "?" if self.session.my_color is None else bool_to_color(self.session.my_color)
        self.color_var.set(f"Your color: {myc}")

        turn = "Your turn" if self.session.is_my_turn() else "Opponent turn"
        if self.session.state == "PENDING":
            turn = "Pending (invite/accept)"
        if self.session.state == "FINISHED":
            turn = f"Finished ({self.session.result or '—'})"

        pending_out = ""
        if self.session.pending_outgoing:
            pending_out = f" • Pending: {self.session.pending_outgoing.get('type')} {self.session.pending_outgoing.get('uci','')}".strip()

        self.status_var.set(f"{self.session.state} • {turn}{pending_out}")

        if self.session.state == "PENDING":
            self.pending_frame.grid()
        else:
            self.pending_frame.grid_remove()

    def _copy_text(self, text: str):
        tip = "\n\nTip: Make sure paste is enabled in EQ (see Help tab)."
        if HAS_CLIP:
            pyperclip.copy(text)
            messagebox.showinfo(APP_NAME, f"Copied to clipboard:\n\n{text}{tip}")
        else:
            messagebox.showinfo(APP_NAME, f"Copy this:\n\n{text}{tip}")

    def copy_accept(self):
        self._copy_text(self._make_tell(f"!chess accept {self.session.game_id}"))

    def copy_deny(self):
        self._copy_text(self._make_tell(f"!chess deny {self.session.game_id}"))

    def copy_forfeit(self):
        self._copy_text(self._make_tell(f"!chess forfeit {self.session.game_id}"))

    def copy_nudge(self):
        t = now_ts()
        if (t - (self.session.last_nudge_at or 0.0)) < NUDGE_COOLDOWN_SEC:
            remaining = int(NUDGE_COOLDOWN_SEC - (t - self.session.last_nudge_at))
            messagebox.showwarning(APP_NAME, f"Nudge cooldown active ({remaining}s remaining).")
            return
        self.session.last_nudge_at = t
        self.session.persist()
        self._copy_text(self._make_tell(f"!chess nudge {self.session.game_id}"))

    def _on_pick_move(self, from_sq: int, to_sq: int):
        if self.session.state != "ACTIVE" or not self.session.is_my_turn():
            return

        b = self.session.board()
        move = chess.Move(from_sq, to_sq)

        if move not in b.legal_moves:
            promo = chess.Move(from_sq, to_sq, promotion=chess.QUEEN)
            if promo in b.legal_moves:
                move = promo
            else:
                return

        self.pending_move_uci = move.uci()
        self.refresh()

    def confirm_move(self):
        if not self.pending_move_uci:
            return
        self.session.pending_outgoing = {"type": "move", "uci": self.pending_move_uci, "ts": now_ts()}
        self.session.persist()
        self._copy_text(self._make_tell(f"!chess move {self.session.game_id} {self.pending_move_uci}"))
        self.pending_move_uci = None
        self.refresh()

    def cancel_move(self):
        self.pending_move_uci = None
        self.refresh()

    def export_pgn_copy(self):
        pgn = self.app.session_to_pgn(self.session)
        self._copy_text(pgn)

    def export_pgn_file(self):
        pgn = self.app.session_to_pgn(self.session)
        path = filedialog.asksaveasfilename(
            title="Save PGN",
            defaultextension=".pgn",
            filetypes=[("PGN files", "*.pgn"), ("All files", "*.*")]
        )
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(pgn)
        messagebox.showinfo(APP_NAME, f"Saved PGN:\n{path}")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        ensure_dirs()

        self.title(APP_NAME)
        self.geometry("1120x700")

        self.in_q: "queue.Queue[dict]" = queue.Queue()
        self.tailer: Optional[LogTailer] = None

        self.settings: Dict[str, Any] = safe_read_json(SETTINGS_PATH, {})
        self._migrate_old_log_setting()

        self.sessions: Dict[str, GameSession] = {}
        self.tabs: Dict[str, GameTab] = {}
        self.invites: Dict[str, Dict[str, Any]] = {}  # game_id -> invite dict
        self.prev_turn_state: Dict[str, bool] = {}

        self._build_ui()
        self._load_games()

        self.after(120, self._pump_queue)

    # ---- Logs folder + active file helpers ----
    def _migrate_old_log_setting(self):
        old = (self.settings.get("log_path") or "").strip()
        if old and os.path.exists(old) and not self.settings.get("log_dir"):
            self.settings["log_dir"] = os.path.dirname(old)
            self.settings["active_log_file"] = os.path.basename(old)
            self.save_settings()

    def ensure_log_dir(self) -> bool:
        log_dir = (self.settings.get("log_dir") or "").strip()
        if log_dir and os.path.isdir(log_dir):
            return True

        messagebox.showinfo(
            APP_NAME,
            "First-time setup:\n\nSelect your EverQuest Logs folder.\n"
            "Tip: In-game, make sure /log on is enabled."
        )
        p = filedialog.askdirectory(title="Select EverQuest Logs folder")
        if not p:
            return False
        self.settings["log_dir"] = p
        self.save_settings()
        return True

    def scan_log_files(self) -> List[str]:
        log_dir = (self.settings.get("log_dir") or "").strip()
        if not log_dir or not os.path.isdir(log_dir):
            return []
        files = []
        for fn in os.listdir(log_dir):
            lo = fn.lower()
            if lo.startswith("eqlog_") and lo.endswith(".txt"):
                files.append(fn)
        files.sort(key=str.lower)
        return files

    def get_active_log_path(self) -> Optional[str]:
        log_dir = (self.settings.get("log_dir") or "").strip()
        fn = (self.settings.get("active_log_file") or "").strip()
        if not log_dir or not fn:
            return None
        path = os.path.join(log_dir, fn)
        return path if os.path.exists(path) else None

    def set_active_log_file(self, filename: str):
        self.settings["active_log_file"] = filename
        self.save_settings()

    def restart_reader_if_running(self):
        if self.tailer is None:
            return
        self.stop_reader()
        self.start_reader()

    # ---- UI ----
    def _build_ui(self):
        top = ttk.Frame(self)
        top.pack(side=tk.TOP, fill=tk.X, padx=8, pady=8)

        ttk.Button(top, text="Start log reader", command=self.start_reader).pack(side=tk.LEFT)
        ttk.Button(top, text="Stop", command=self.stop_reader).pack(side=tk.LEFT, padx=6)

        ttk.Separator(self).pack(fill=tk.X, padx=8, pady=(0, 8))

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        self.invites_tab = InvitesTab(self.nb, self)
        self.help_tab = HelpTab(self.nb)
        self.settings_tab = SettingsTab(self.nb, self)

        self.nb.add(self.invites_tab, text="📥 Invites")
        self.nb.add(self.help_tab, text="📖 Help")
        self.nb.add(self.settings_tab, text="⚙️ Settings")

        self._add_quick_invite_bar()

    def _add_quick_invite_bar(self):
        bar = ttk.LabelFrame(self.invites_tab, text="Create new invite")
        bar.pack(fill=tk.X, padx=8, pady=(0, 8))

        ttk.Label(bar, text="Opponent").grid(row=0, column=0, padx=6, pady=6, sticky="w")
        self.new_opp = ttk.Entry(bar, width=18)
        self.new_opp.grid(row=0, column=1, padx=6, pady=6, sticky="w")

        ttk.Label(bar, text="Game ID").grid(row=0, column=2, padx=6, pady=6, sticky="w")
        self.new_gid = ttk.Entry(bar, width=14)
        self.new_gid.grid(row=0, column=3, padx=6, pady=6, sticky="w")
        self.new_gid.insert(0, f"g{int(time.time())}")

        ttk.Label(bar, text="You are").grid(row=0, column=4, padx=6, pady=6, sticky="w")
        self.new_color = ttk.Combobox(bar, values=["white", "black"], state="readonly", width=8)
        self.new_color.grid(row=0, column=5, padx=6, pady=6, sticky="w")
        self.new_color.set("white")

        ttk.Button(bar, text="Create & copy INVITE tell", command=self.create_invite).grid(row=0, column=6, padx=6, pady=6, sticky="w")
        bar.columnconfigure(7, weight=1)

    # ---- Settings storage ----
    def save_settings(self):
        safe_write_json(SETTINGS_PATH, self.settings)

    # ---- Block list ----
    def blocked_users(self) -> List[str]:
        return list(self.settings.get("blocked_users", []))

    def is_blocked(self, name: str) -> bool:
        bn = (name or "").strip().lower()
        return any(bn == (u or "").strip().lower() for u in self.blocked_users())

    def add_blocked_user(self, name: str):
        lst = self.settings.get("blocked_users", [])
        if not isinstance(lst, list):
            lst = []
        if not any(name.strip().lower() == (u or "").strip().lower() for u in lst):
            lst.append(name.strip())
        self.settings["blocked_users"] = lst
        self.save_settings()

    def remove_blocked_user(self, name: str):
        bn = name.strip().lower()
        lst = [u for u in self.blocked_users() if (u or "").strip().lower() != bn]
        self.settings["blocked_users"] = lst
        self.save_settings()

    # ---- Log reader controls ----
    def start_reader(self):
        if not self.ensure_log_dir():
            return

        # If active not set, choose first available log
        if not (self.settings.get("active_log_file") or "").strip():
            files = self.scan_log_files()
            if not files:
                messagebox.showwarning(APP_NAME, "No eqlog_*.txt found in that folder yet.\n\nType /log on in game first.")
                self.nb.select(self.settings_tab)
                return
            self.set_active_log_file(files[0])
            try:
                self.settings_tab.refresh_log_list()
            except Exception:
                pass

        log_path = self.get_active_log_path()
        if not log_path:
            messagebox.showwarning(APP_NAME, "Active log file not found.\n\nPick a different character log in Settings.")
            self.nb.select(self.settings_tab)
            return

        self.stop_reader()
        self.tailer = LogTailer(log_path, self.in_q)
        self.tailer.start()
        messagebox.showinfo(APP_NAME, f"Log reader started.\n\nTailing:\n{log_path}\n\n(Only new lines will be processed.)")

    def stop_reader(self):
        if self.tailer:
            self.tailer.stop()
            self.tailer = None

    # ---- Games/tabs ----
    def _load_games(self):
        for fn in os.listdir(GAMES_DIR):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(GAMES_DIR, fn)
            try:
                s = GameSession.load(path)
                self.sessions[s.game_id] = s
            except Exception:
                continue

        for gid in sorted(self.sessions.keys()):
            self.ensure_game_tab(gid)

        self.refresh_all()

    def ensure_game_tab(self, game_id: str):
        if game_id in self.tabs:
            return
        s = self.sessions[game_id]
        tab = GameTab(self.nb, self, s)
        self.tabs[game_id] = tab
        self.nb.add(tab, text=self.tab_title(s))

    def close_game_tab(self, game_id: str):
        tab = self.tabs.get(game_id)
        if not tab:
            return
        idx = self.nb.index(tab)
        self.nb.forget(idx)
        self.tabs.pop(game_id, None)

    def tab_title(self, s: GameSession) -> str:
        return f"{tab_badge(s.state, s.is_my_turn(), s.has_pending_outgoing())} {s.opponent} [{s.game_id}]"

    def refresh_all(self):
        for gid, s in self.sessions.items():
            was = self.prev_turn_state.get(gid, False)
            now = s.is_my_turn()
            if (not was) and now and s.state == "ACTIVE":
                if bool(self.settings.get("sound_enabled", True)):
                    self.play_turn_sound()
            self.prev_turn_state[gid] = now

        for gid, tab in list(self.tabs.items()):
            s = self.sessions.get(gid)
            if not s:
                continue
            tab.refresh()
            try:
                idx = self.nb.index(tab)
                self.nb.tab(idx, text=self.tab_title(s))
            except Exception:
                pass

        self.invites_tab.refresh()

    # ---- Sound ----
    def play_turn_sound(self):
        st = (self.settings.get("sound_type") or "bell").strip().lower()
        if st == "beep" and HAS_WINSOUND:
            freq = int(self.settings.get("beep_freq", 900))
            ms = int(self.settings.get("beep_ms", 180))
            try:
                winsound.Beep(freq, ms)
                return
            except Exception:
                pass
        try:
            self.bell()
        except Exception:
            pass

    # ---- Outgoing ----
    def copy_outgoing(self, text: str):
        tip = "\n\nTip: Make sure paste is enabled in EQ (see Help tab)."
        if HAS_CLIP:
            pyperclip.copy(text)
            messagebox.showinfo(APP_NAME, f"Copied:\n\n{text}{tip}")
        else:
            messagebox.showinfo(APP_NAME, f"Copy this:\n\n{text}{tip}")

    def create_invite(self):
        opp = self.new_opp.get().strip()
        gid = self.new_gid.get().strip()
        myc = color_to_bool(self.new_color.get().strip())

        if not opp or not gid or myc is None:
            messagebox.showwarning(APP_NAME, "Enter opponent, game id, and your color.")
            return
        if self.is_blocked(opp):
            messagebox.showwarning(APP_NAME, f"{opp} is blocked (unblock them in Settings if needed).")
            return
        if gid in self.sessions:
            messagebox.showwarning(APP_NAME, "That game ID already exists.")
            return

        s = GameSession(game_id=gid, opponent=opp, my_color=myc, state="PENDING")
        s.persist()
        self.sessions[gid] = s
        self.ensure_game_tab(gid)
        self.refresh_all()

        self.copy_outgoing(f"/tell {opp} !chess invite {gid} {bool_to_color(myc)}")
        self.new_gid.delete(0, tk.END)
        self.new_gid.insert(0, f"g{int(time.time())}")

    # ---- Event loop ----
    def _pump_queue(self):
        try:
            while True:
                evt = self.in_q.get_nowait()
                self._handle_event(evt)
        except queue.Empty:
            pass
        self.after(120, self._pump_queue)

    def _handle_event(self, evt: Dict[str, Any]):
        if evt.get("type") == "error":
            messagebox.showerror(APP_NAME, f"Log reader error:\n{evt.get('error')}")
            return
        if evt.get("type") != "tell":
            return

        direction = evt.get("dir")
        peer = evt.get("peer", "")
        msg = evt.get("msg", "")

        cmd = self.parse_chess_cmd(msg)
        if not cmd:
            return

        op = cmd["op"]
        gid = cmd["game_id"]

        if direction == "in" and self.is_blocked(peer):
            return

        if op == "invite" and direction == "in":
            their_color = color_to_bool(cmd.get("color", ""))
            if their_color is None:
                return
            self.invites[gid] = {
                "game_id": gid,
                "from": peer,
                "their_color": bool_to_color(their_color),
                "ts": now_ts(),
            }
            self.refresh_all()
            return

        s = self.sessions.get(gid)
        if not s:
            return

        if peer.strip().lower() != s.opponent.strip().lower():
            return

        if op == "accept":
            s.state = "ACTIVE"
            s.persist()
            self.invites.pop(gid, None)
            self.refresh_all()
            return

        if op == "deny":
            s.state = "FINISHED"
            s.result = "denied"
            s.persist()
            self.invites.pop(gid, None)
            self.refresh_all()
            return

        if op == "forfeit":
            s.state = "FINISHED"
            s.result = "forfeit" if direction == "out" else "opponent forfeit"
            s.persist()
            self.refresh_all()
            return

        if op == "nudge":
            if direction == "in":
                messagebox.showinfo(APP_NAME, f"Nudge from {s.opponent} in game {gid}.")
            return

        if op == "move":
            uci = cmd.get("uci", "")
            if direction == "out" and s.pending_outgoing.get("type") == "move":
                if s.pending_outgoing.get("uci") == uci:
                    s.pending_outgoing = {}
            self.apply_move(s, uci)
            s.persist()
            self.refresh_all()
            return

    def parse_chess_cmd(self, msg: str) -> Optional[Dict[str, str]]:
        msg = msg.strip()
        if not msg.lower().startswith("!chess"):
            return None
        parts = msg.split()
        if len(parts) < 3:
            return None
        op = parts[1].lower()
        gid = parts[2]

        if op == "invite" and len(parts) >= 4:
            return {"op": "invite", "game_id": gid, "color": parts[3]}
        if op in ("accept", "deny", "nudge", "forfeit"):
            return {"op": op, "game_id": gid}
        if op == "move" and len(parts) >= 4:
            return {"op": "move", "game_id": gid, "uci": parts[3]}
        return None

    def apply_move(self, s: GameSession, uci: str):
        uci = (uci or "").strip()
        b = s.board()
        try:
            mv = chess.Move.from_uci(uci)
        except Exception:
            return
        if mv not in b.legal_moves:
            return

        mover = bool_to_color(b.turn)
        san = b.san(mv)
        b.push(mv)
        s.fen = b.fen()
        s.moves.append(asdict(MoveRecord(san=san, uci=uci, ts=now_ts(), by=mover)))

        if b.is_checkmate():
            s.state = "FINISHED"
            winner = not b.turn
            s.result = "1-0" if winner == chess.WHITE else "0-1"
        elif b.is_stalemate() or b.is_insufficient_material() or b.can_claim_fifty_moves() or b.can_claim_threefold_repetition():
            s.state = "FINISHED"
            s.result = "1/2-1/2"

    def session_to_pgn(self, s: GameSession) -> str:
        import chess.pgn

        game = chess.pgn.Game()
        game.headers["Event"] = "P99 Tell Chess"
        game.headers["White"] = (s.opponent if s.my_color == chess.BLACK else "You")
        game.headers["Black"] = ("You" if s.my_color == chess.BLACK else s.opponent)
        if s.result:
            game.headers["Result"] = s.result

        node = game
        b = chess.Board()
        for md in (s.moves or []):
            uci = md.get("uci", "")
            try:
                mv = chess.Move.from_uci(uci)
            except Exception:
                break
            if mv not in b.legal_moves:
                break
            node = node.add_variation(mv)
            b.push(mv)

        exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
        return game.accept(exporter)


def main():
    ensure_dirs()
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
