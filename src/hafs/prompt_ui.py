"""Real-time interactive terminal prompt with live slash-command (/) dropdown menu.

Zero external dependencies: uses POSIX termios + ANSI escape sequences on TTY,
and falls back cleanly to standard `input()` on non-TTY streams or Windows.
"""

from __future__ import annotations

import builtins
import os
import select
import shutil
import sys
from dataclasses import dataclass
from typing import Any, Callable

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX fallback
    termios = None  # type: ignore[assignment]

_ORIG_INPUT = builtins.input


@dataclass(frozen=True)
class SlashOption:
    command: str
    insert_text: str
    description: str
    submit_on_enter: bool = True


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…" if limit > 1 else text[:limit]


def _ordered_mode_names(rt: Any) -> list[str]:
    if not rt or not getattr(rt, "mode_manager", None):
        return ["plan", "build", "orkes", "orchestrator"]
    names = list(rt.mode_manager.names())
    preferred = [n for n in ("plan", "build", "orkes", "orchestrator") if n in names]
    rest = [n for n in names if n not in preferred]
    return preferred + rest


def build_slash_options(text: str, rt: Any = None) -> list[SlashOption]:
    """Return matching slash commands / sub-options for the current input buffer."""
    if not text.startswith("/"):
        return []

    mm = getattr(rt, "mode_manager", None) if rt is not None else None
    active_mode = mm.active_name if mm is not None else ""
    sr = getattr(rt, "skill_registry", None) if rt is not None else None

    # Sub-menu: /mode <name>
    if text.startswith("/mode "):
        arg = text[len("/mode ") :].strip().lower()
        opts: list[SlashOption] = []
        for name in _ordered_mode_names(rt):
            m = mm.get(name) if mm is not None else None
            desc = m.description if m is not None else ""
            tags: list[str] = []
            if name == active_mode:
                tags.append("aktif")
            if m is not None and m.read_only:
                tags.append("read-only")
            prefix = f"[{', '.join(tags)}] " if tags else ""
            opts.append(
                SlashOption(
                    command=f"/mode {name}",
                    insert_text=f"/mode {name}",
                    description=f"{prefix}{desc}",
                    submit_on_enter=True,
                )
            )
        if not arg:
            return opts
        starts = [o for o in opts if o.command[len("/mode ") :].lower().startswith(arg)]
        contains = [o for o in opts if o not in starts and (arg in o.command.lower() or arg in o.description.lower())]
        return starts + contains

    # Sub-menu: /skill load <name>
    if text.startswith("/skill load "):
        arg = text[len("/skill load ") :].strip().lower()
        if sr is None or len(sr) == 0:
            return [
                SlashOption(
                    command="/skills",
                    insert_text="/skills",
                    description="Belum ada skill terpasang di spec/folder skills",
                    submit_on_enter=True,
                )
            ]
        s_opts = []
        for s_name in sr.names():
            s = sr.get(s_name)
            if s is None:
                continue
            s_opts.append(
                SlashOption(
                    command=f"/skill load {s.name}",
                    insert_text=f"/skill load {s.name}",
                    description=s.description,
                    submit_on_enter=True,
                )
            )
        if not arg:
            return s_opts
        starts = [o for o in s_opts if o.command[len("/skill load ") :].lower().startswith(arg)]
        contains = [o for o in s_opts if o not in starts and (arg in o.command.lower() or arg in o.description.lower())]
        return starts + contains

    if text.startswith("/skill "):
        return [
            SlashOption(
                command="/skill load",
                insert_text="/skill load ",
                description="Muat instruksi skill (SKILL.md) ke context",
                submit_on_enter=False,
            ),
            SlashOption(
                command="/skills",
                insert_text="/skills",
                description="Lihat daftar semua skill yang terpasang",
                submit_on_enter=True,
            ),
        ]

    # Only show top-level menu when still typing the command token (no space yet)
    if " " in text:
        return []

    def _mode_tag(name: str) -> str:
        return " [aktif]" if active_mode == name else ""

    catalog: list[SlashOption] = [
        SlashOption(
            command="/plan",
            insert_text="/plan",
            description=f"Mode PLAN [read-only]: analisis & susun rencana tanpa ubah file{_mode_tag('plan')}",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/build",
            insert_text="/build",
            description=f"Mode BUILD: implementasi kode, edit file & sandbox test{_mode_tag('build')}",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/orkes",
            insert_text="/orkes",
            description=f"Mode ORKES: orkestrator & delegasi subtugas ke sub-agent{_mode_tag('orkes')}",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/mode",
            insert_text="/mode ",
            description="Pilih/ganti mode aktif (termasuk mode kustom)",
            submit_on_enter=False,
        ),
        SlashOption(
            command="/modes",
            insert_text="/modes",
            description="Tampilkan semua mode aktif, bawaan & kustom",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/tools",
            insert_text="/tools",
            description="Lihat daftar tool yang diizinkan pada mode saat ini",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/skills",
            insert_text="/skills",
            description="Lihat daftar skill (SKILL.md) yang terpasang",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/skill",
            insert_text="/skill load ",
            description="Muat instruksi skill tertentu ke context percakapan",
            submit_on_enter=False,
        ),
        SlashOption(
            command="/mcp",
            insert_text="/mcp",
            description="Lihat status server MCP & daftar tool eksternal",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/subagent",
            insert_text="/subagent",
            description="Lihat konfigurasi & batas delegasi sub-agent",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/status",
            insert_text="/status",
            description="Ringkasan harness, profil (dev/prod), model & token",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/clear",
            insert_text="/clear",
            description="Bersihkan riwayat percakapan sesi saat ini",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/help",
            insert_text="/help",
            description="Tampilkan ringkasan semua fitur & perintah",
            submit_on_enter=True,
        ),
        SlashOption(
            command="/exit",
            insert_text="/exit",
            description="Keluar dari sesi interaktif",
            submit_on_enter=True,
        ),
    ]

    q = text.lower()
    if q == "/":
        return catalog
    starts = [o for o in catalog if o.command.lower().startswith(q)]
    contains = [o for o in catalog if o not in starts and (q[1:] in o.command.lower() or q[1:] in o.description.lower())]
    return starts + contains


class PromptState:
    """Testable keystroke state machine for the interactive line editor + slash menu."""

    def __init__(
        self,
        get_options: Callable[[str], list[SlashOption]],
        history: list[str] | None = None,
    ) -> None:
        self._get_options = get_options
        self._history = list(history or [])
        self._hist_idx: int | None = None
        self._saved_draft: str = ""
        self.buf: list[str] = []
        self.pos: int = 0
        self.selected: int = 0
        self.scroll_top: int = 0
        self.menu_dismissed: bool = False
        self.options: list[SlashOption] = []

    @property
    def text(self) -> str:
        return "".join(self.buf)

    @property
    def menu_open(self) -> bool:
        return not self.menu_dismissed and bool(self.options)

    def _refresh_options(self, *, reset_dismissed: bool = False) -> None:
        if reset_dismissed:
            self.menu_dismissed = False
        new_opts = self._get_options(self.text)
        if [o.command for o in new_opts] != [o.command for o in self.options]:
            self.selected = 0
            self.scroll_top = 0
        self.options = new_opts
        if self.options and self.selected >= len(self.options):
            self.selected = len(self.options) - 1

    def _set_text(self, value: str, *, reset_dismissed: bool = True) -> None:
        self.buf = list(value)
        self.pos = len(self.buf)
        self._refresh_options(reset_dismissed=reset_dismissed)

    def handle_key(self, key: str, char: str = "") -> str | None:
        """Process one key event. Returns final submitted string on submit, or None."""
        if key == "CTRL_C":
            if self.buf:
                self._set_text("", reset_dismissed=True)
                self._hist_idx = None
                return None
            raise KeyboardInterrupt

        if key == "CTRL_D":
            if not self.buf:
                raise EOFError
            if self.pos < len(self.buf):
                self.buf.pop(self.pos)
                self._refresh_options(reset_dismissed=True)
            return None

        if key == "ESC":
            if self.menu_open:
                self.menu_dismissed = True
            return None

        if key == "UP" or key == "SHIFT_TAB":
            if self.menu_open:
                self.selected = (self.selected - 1) % len(self.options)
            elif key == "UP" and self._history:
                if self._hist_idx is None:
                    self._saved_draft = self.text
                    self._hist_idx = len(self._history) - 1
                elif self._hist_idx > 0:
                    self._hist_idx -= 1
                self._set_text(self._history[self._hist_idx], reset_dismissed=False)
                self.menu_dismissed = True
            return None

        if key == "DOWN":
            if self.menu_open:
                self.selected = (self.selected + 1) % len(self.options)
            elif self._hist_idx is not None:
                if self._hist_idx < len(self._history) - 1:
                    self._hist_idx += 1
                    self._set_text(self._history[self._hist_idx], reset_dismissed=False)
                    self.menu_dismissed = True
                else:
                    self._hist_idx = None
                    self._set_text(self._saved_draft, reset_dismissed=False)
            return None

        if key == "LEFT":
            if self.pos > 0:
                self.pos -= 1
            return None

        if key == "RIGHT":
            if self.pos < len(self.buf):
                self.pos += 1
            return None

        if key == "HOME":
            self.pos = 0
            return None

        if key == "END":
            self.pos = len(self.buf)
            return None

        if key == "BACKSPACE":
            if self.pos > 0:
                self.pos -= 1
                self.buf.pop(self.pos)
                self._hist_idx = None
                self._refresh_options(reset_dismissed=True)
            return None

        if key == "DELETE":
            if self.pos < len(self.buf):
                self.buf.pop(self.pos)
                self._hist_idx = None
                self._refresh_options(reset_dismissed=True)
            return None

        if key == "CLEAR_LINE":
            self._set_text("", reset_dismissed=True)
            self._hist_idx = None
            return None

        if key == "DELETE_WORD":
            while self.pos > 0 and self.buf[self.pos - 1] == " ":
                self.pos -= 1
                self.buf.pop(self.pos)
            while self.pos > 0 and self.buf[self.pos - 1] != " ":
                self.pos -= 1
                self.buf.pop(self.pos)
            self._refresh_options(reset_dismissed=True)
            return None

        if key == "TAB":
            if self.menu_open:
                chosen = self.options[self.selected]
                self._set_text(chosen.insert_text, reset_dismissed=True)
            return None

        if key == "ENTER":
            if self.menu_open:
                chosen = self.options[self.selected]
                if not chosen.submit_on_enter:
                    self._set_text(chosen.insert_text, reset_dismissed=True)
                    return None
                self._set_text(chosen.insert_text, reset_dismissed=False)
                return chosen.insert_text.strip()
            return self.text

        if key == "CHAR" and char:
            self.buf.insert(self.pos, char)
            self.pos += 1
            self._hist_idx = None
            self._refresh_options(reset_dismissed=True)
            return None

        return None


def render_frame(
    prompt_label: str,
    state: PromptState,
    *,
    cols: int = 80,
    rows: int = 24,
    max_visible: int = 14,
) -> str:
    """Build one atomic ANSI frame for the prompt line + live dropdown menu."""
    text = state.text
    prompt_len = len(prompt_label)
    avail = max(10, cols - prompt_len - 1)
    if len(text) <= avail:
        vis_text = text
        cursor_col = prompt_len + state.pos
    else:
        start = max(0, state.pos - avail + 1)
        vis_text = text[start : start + avail]
        cursor_col = prompt_len + (state.pos - start)

    parts: list[str] = [f"\r\x1b[2K{prompt_label}{vis_text}"]

    if state.menu_open:
        opts = state.options
        visible_limit = max(3, min(max_visible, rows - 4))
        if state.selected < state.scroll_top:
            state.scroll_top = state.selected
        elif state.selected >= state.scroll_top + visible_limit:
            state.scroll_top = state.selected - visible_limit + 1
        window = opts[state.scroll_top : state.scroll_top + visible_limit]

        counter = f" ({state.selected + 1}/{len(opts)})" if len(opts) > visible_limit else ""
        hint = _truncate(f"  ↑↓ pilih • Tab lengkapi • Enter jalankan • Esc tutup{counter}", cols - 1)
        parts.append(f"\n\r\x1b[2K\x1b[2m{hint}\x1b[0m")

        cmd_width = min(20, max(len(o.command) for o in opts) + 2)
        max_desc = max(0, cols - 2 - cmd_width - 1)

        for offset, opt in enumerate(window):
            idx = state.scroll_top + offset
            cmd_padded = _truncate(opt.command, cmd_width - 1).ljust(cmd_width)
            desc = _truncate(opt.description, max_desc)
            if idx == state.selected:
                parts.append(f"\n\r\x1b[2K\x1b[1;36m❯ \x1b[7m{cmd_padded}{desc}\x1b[0m")
            else:
                parts.append(f"\n\r\x1b[2K  \x1b[36m{cmd_padded}\x1b[0m\x1b[2m{desc}\x1b[0m")

        drawn_lines = 1 + len(window)
        parts.append(f"\x1b[J\x1b[{drawn_lines}A")
    else:
        parts.append("\x1b[J")

    parts.append(f"\r\x1b[{cursor_col}C" if cursor_col > 0 else "\r")
    return "".join(parts)


def _read_key(fd: int) -> tuple[str, str]:
    b = os.read(fd, 1)
    if not b:
        return ("CTRL_D", "")
    b0 = b[0]

    if b0 == 3:
        return ("CTRL_C", "")
    if b0 == 4:
        return ("CTRL_D", "")
    if b0 in (10, 13):
        return ("ENTER", "")
    if b0 == 9:
        return ("TAB", "")
    if b0 in (8, 127):
        return ("BACKSPACE", "")
    if b0 == 1:
        return ("HOME", "")
    if b0 == 5:
        return ("END", "")
    if b0 == 21:
        return ("CLEAR_LINE", "")
    if b0 == 23:
        return ("DELETE_WORD", "")
    if b0 == 14:
        return ("DOWN", "")
    if b0 == 16:
        return ("UP", "")

    if b0 == 27:  # ESC or escape sequence
        ready, _, _ = select.select([fd], [], [], 0.03)
        if not ready:
            return ("ESC", "")
        seq = os.read(fd, 1)
        if seq in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.03)
            if not ready2:
                return ("ESC", "")
            code = os.read(fd, 1)
            # Collect multi-byte CSI params (e.g. \x1b[3~, \x1b[1;5C) until final byte 0x40..0x7E
            buf = bytearray(code)
            while buf and not (0x40 <= buf[-1] <= 0x7E) and len(buf) < 12:
                r, _, _ = select.select([fd], [], [], 0.02)
                if not r:
                    break
                nxt = os.read(fd, 1)
                if not nxt:
                    break
                buf.extend(nxt)
            cs = bytes(buf)
            if cs == b"A":
                return ("UP", "")
            if cs == b"B":
                return ("DOWN", "")
            if cs == b"C":
                return ("RIGHT", "")
            if cs == b"D":
                return ("LEFT", "")
            if cs in (b"H", b"1~", b"7~"):
                return ("HOME", "")
            if cs in (b"F", b"4~", b"8~"):
                return ("END", "")
            if cs == b"3~":
                return ("DELETE", "")
            if cs == b"Z":
                return ("SHIFT_TAB", "")
        return ("IGNORE", "")

    if b0 < 32:
        return ("IGNORE", "")

    # Decode printable ASCII or multi-byte UTF-8
    if b0 >= 0x80:
        if (b0 & 0xE0) == 0xC0:
            need = 1
        elif (b0 & 0xF0) == 0xE0:
            need = 2
        elif (b0 & 0xF8) == 0xF0:
            need = 3
        else:
            need = 0
        raw = bytearray(b)
        for _ in range(need):
            nxt = os.read(fd, 1)
            if not nxt:
                break
            raw.extend(nxt)
        return ("CHAR", raw.decode("utf-8", errors="replace"))

    return ("CHAR", chr(b0))


def read_interactive_line(
    prompt_label: str,
    *,
    get_options: Callable[[str], list[SlashOption]],
    history: list[str] | None = None,
    max_visible: int = 14,
) -> str:
    """Read one line with live slash-command dropdown on POSIX TTY; fallback to input() otherwise."""
    if (
        builtins.input is not _ORIG_INPUT
        or termios is None
        or not (sys.stdin.isatty() and sys.stdout.isatty())
    ):
        return builtins.input(prompt_label)

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    new_attrs = list(old_attrs)
    # Disable canonical line-buffering, local echo, and ISIG so every keystroke renders live
    new_attrs[3] = new_attrs[3] & ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    cc = list(old_attrs[6])
    cc[termios.VMIN] = 1
    cc[termios.VTIME] = 0
    new_attrs[6] = cc

    state = PromptState(get_options, history=history)

    def _draw() -> None:
        size = shutil.get_terminal_size((80, 24))
        frame = render_frame(
            prompt_label,
            state,
            cols=size.columns,
            rows=size.lines,
            max_visible=max_visible,
        )
        sys.stdout.write(frame)
        sys.stdout.flush()

    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
        _draw()
        while True:
            key, char = _read_key(fd)
            if key == "IGNORE":
                continue
            try:
                submitted = state.handle_key(key, char)
            except (KeyboardInterrupt, EOFError):
                # Erase any open dropdown cleanly before propagating
                sys.stdout.write(f"\r\x1b[2K{prompt_label}{state.text}\x1b[J\r\n")
                sys.stdout.flush()
                raise
            if submitted is not None:
                sys.stdout.write(f"\r\x1b[2K{prompt_label}{submitted}\x1b[J\r\n")
                sys.stdout.flush()
                return submitted
            _draw()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
