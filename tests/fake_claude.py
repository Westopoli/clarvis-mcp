#!/usr/bin/env python3
"""Fake Claude Code TUI for clarvis-mcp tests. Run it inside a tmux pane.

Layout copied from the real captures in tests/fixtures/pane_win*.ansi:
  history lines
  rule line (SGR 38;5;244, U+2500 repeated)
  ``❯`` + NBSP + draft   (ghost/placeholder text is wrapped in SGR dim ``\\x1b[2m``)
  rule line
  three status lines (model / ctx / name)
  mode line: ``  ⏵⏵ bypass permissions on (shift+tab to cycle)``

Keys: printable text goes into the box; Backspace deletes; Enter submits (clears the box and
prints ``● got: <text>``); BTab (``ESC [ Z``) cycles the mode line through MODES in order;
Escape interrupts (prints ``⎿ Interrupted by user``, clears busy); C-u clears the box;
C-c exits. With a permission prompt up, 1/2/3 choose, Up/Down move, Enter takes the highlighted
option, Escape denies; the outcome prints as ``● permission: <allow|always|deny>``.

Flags:
  --draft TEXT          start with TEXT parked as a real draft
  --placeholder TEXT    start with TEXT as dim ghost text (not a draft)
  --mode NAME           start in a mode (default|accept-edits|plan|bypass|auto); default: default
  --unrecognised        draw an old box-drawing layout (╭─ │ > ╰─) that the parser must refuse
  --permission          start with a permission prompt showing
  --busy                start "working" (spinner line, ``esc to interrupt`` on the mode line)
  --no-cycle            BTab does nothing (mode can never be reached)
  --keylog PATH         append one JSON line per key received (token names, not raw bytes)
  --ignore-cu           C-u is logged but clears nothing
  --cu-ignore-first N   the first N C-u presses are logged but clear nothing; later ones work
  --drop-chars          typed characters are logged but never reach the box
  --char-delay MS       sleep MS per typed character (makes interleaving visible in the keylog)
  --title NAME          titled top rule (``──── NAME ─``), as pane_win3
  --footer TEXT         notice row below the mode line, right aligned (repeatable)
  --status-rows N       status rows between box and mode line: 2, 3 (default) or 4
  --trailer TEXT        text appended to the mode line, e.g. ' · PR #4 · ← 2 agents'
  --slash-menu          while the draft is ``/word`` (no space) the mode line is replaced by a menu;
                        Enter submits the highlighted item (exact match first), not the draft
  --wrap                wrap drafts (word boundaries, width-2, continuation lines indented 2 spaces)
  --lag MS              sleep MS before every redraw
  --paste-collapse N    like the real Claude Code: when one read from the terminal delivers more than N typed
                        characters in a row, they become the placeholder ``[Pasted text #K +0 lines]`` in the draft
                        (keylog: one ``paste`` key carrying the text). Chunks of at most N characters type normally.
  --ghost-line2 TEXT    empty first box line, dim ghost TEXT on the second box line only
Question menu family (AskUserQuestion; copied from tests/fixtures/menu_* and DESIGN.md "Question menus"):
  --menu                start with a question menu up (default: Color single-select, Fruits multi-select) that
                        replaces the input box, as in the real UI; a parked --draft is hidden, then returns
  --menu-spec JSON      questions: [{"name","question","multi","options":[{"label","description"}],
                        "free_text": true}]; options may also be plain strings (description = label);
                        a description may hold ``\\n`` for a wrapped (two-line) description
  --menu-tab N          start on tab N (0..len(questions); the last index is the Submit tab = Review screen)
  --menu-ctl PATH       test control file: lines ``tab N`` / ``cursor N`` change the menu without a key being
                        logged (simulates the menu changing between a tool's read and its key presses)
  --menu-ignore-tabs    Tab/BTab/Left/Right do nothing
  --menu-drop-text      typing into the free-text row is ignored (the text never shows)
  --menu-bare           real-UI single-question shapes (fixtures menu_single_noheader, menu_real_single1_q,
                        menu_real_single_multi_*): with exactly ONE question the footer says ``↑/↓ to navigate``;
                        if that question is single-select there is no tab bar, only the bare header `` ☐ Name``
                        (no arrows, no Submit tab), no Review screen: Enter or a digit on an option (or Enter on
                        typed free text) finishes the menu with ``● got-menu: {...}``; Tab/Left/Right do nothing.
                        A one-question multi-select keeps its tab bar, Submit row and Review screen
  --menu-qprefix        the question line is prefixed by a dim ``│ `` (fixture menu_single_noheader)
  --menu-unparsable     a question-menu variant the parser must not recognise (no checkbox header, ``▸`` cursor,
                        no input box) that still carries the real footer ``Enter to select · ↑/↓ to navigate ·
                        Esc to cancel``; Escape cancels it (``● menu-cancelled``), other keys do nothing
  --menu-inert          selecting does nothing: digits (unless typed into the free-text row), Space and Enter are
                        ignored; Up/Down/Tab/Escape and typing still work
  Keys in a menu: Up/Down move the cursor (no wrap); Tab/Right next tab, BTab/Left previous (Tab/BTab wrap);
  Enter: single = select the row and go to the next tab; multi = toggle (ASSUMED, not verified), on the Submit
  row = Review screen; Space toggles a multi-select row; a digit selects (single) or toggles (multi) that numbered
  row without moving the cursor (single-select digit = select and advance: ASSUMED, not verified); with the
  cursor on the free-text row every printable character, digits and space included, is typed (ASSUMED) and checks
  the row; Escape cancels the whole menu. Review screen: 1 / Enter on row 1 submits, 2 / Enter on row 2 cancels.
  Outcomes print ``● got-menu: <json {question: answer}>``, ``● menu-cancelled`` or ``● menu-chat``.
  The footer gains ``ctrl+g to edit in VS Code`` once the cursor has been on the free-text row (as the fixtures).
Fidelity notes (with --wrap): drafts wrap at word boundaries to the terminal width minus 2, continuation lines
indented 2 spaces; C-u clears only the last visual line of a wrapped draft; Escape prints
``Interrupted`` only while busy; the busy spinner line does not contain ``esc to interrupt``
(only the mode line does).
"""
from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import sys
import termios
import textwrap
import time
import tty

NBSP = "\xa0"
CURSOR = "❯"
# (name, visible mode line text). ASSUMPTION: cycle order default -> accept-edits -> plan ->
# bypass -> auto. Only "bypass" appears in the real captures; the rest follow an earlier tool's fixtures.
MODES = [
    ("default", "  \x1b[38;5;246m? for shortcuts\x1b[39m"),
    ("accept-edits", "  \x1b[38;5;211m⏵⏵ accept edits on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"),
    ("plan", "  \x1b[38;5;211m⏸ plan mode on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"),
    ("bypass", "  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"),
    ("auto", "  \x1b[38;5;211m⏵⏵ auto mode on\x1b[38;5;246m (shift+tab to cycle)\x1b[39m"),
]
PERM_OPTIONS = ["Yes", "Yes, and don't ask again for this command", "No, and tell Claude what to do differently (esc)"]
PERM_OUTCOME = {1: "allow", 2: "always", 3: "deny"}

KEYS = {
    b"\x1b[Z": "BTab",
    b"\x1b[A": "Up",
    b"\x1b[B": "Down",
    b"\x1b[C": "Right",
    b"\x1b[D": "Left",
    b"\r": "Enter",
    b"\n": "Enter",
    b"\t": "Tab",
    b"\x15": "C-u",
    b"\x03": "C-c",
    b"\x7f": "BSpace",
    b"\x1b": "Escape",
}


MENU_PROMPT_ECHO = [
    "\x1b[48;5;237m❯ \x1b[38;5;231mUse the AskUserQuestion tool right now to ask me two questions and then stop, "
    "do nothing else: question one single-select 'Which color?' with options \x1b[39m",
    "  \x1b[38;5;231mRed, Green, Blue; question two multi-select 'Which fruits?' with options Apple, Pear, Plum.\x1b[39m",
]
DEFAULT_MENU = [
    {"name": "Color", "question": "Which color?", "multi": False, "options": ["Red", "Green", "Blue"]},
    {"name": "Fruits", "question": "Which fruits?", "multi": True, "options": ["Apple", "Pear", "Plum"]},
]
GREY, CYAN, GREEN = "\x1b[38;5;246m", "\x1b[38;5;153m", "\x1b[38;5;114m"


class Menu:
    """An AskUserQuestion menu. Tabs 0..len(qs)-1 are questions; tab len(qs) is the Submit tab (Review screen)."""

    def __init__(self, args):
        qs = json.loads(args.menu_spec) if args.menu_spec else DEFAULT_MENU
        self.qs = []
        for q in qs:
            opts = [(o, o) if isinstance(o, str) else (o["label"], o.get("description", o["label"]))
                    for o in q["options"]]
            self.qs.append({"name": q["name"], "question": q["question"], "multi": bool(q.get("multi")),
                            "options": opts, "free_text": q.get("free_text", True)})
        n = len(self.qs)
        self.tab = args.menu_tab
        self.cursor = 0
        self.sel: list = [None] * n          # single-select: option index, or len(options) for typed text
        self.checked: list[set] = [set() for _ in range(n)]  # multi-select: option indexes (len(options) = typed row)
        self.text = [""] * n
        self.ctrlg = False
        self.ctl = args.menu_ctl
        self.ignore_tabs, self.inert, self.drop_text = args.menu_ignore_tabs, args.menu_inert, args.menu_drop_text
        self.char_delay = args.char_delay
        self.one = args.menu_bare and n == 1
        self.bare = self.one and not self.qs[0]["multi"]
        self.qprefix = args.menu_qprefix
        self.unparsable = args.menu_unparsable

    # ---- model
    @property
    def review(self) -> bool:
        return self.tab >= len(self.qs)

    def rows(self) -> list[tuple]:
        """Rows of the current tab, top to bottom. ('opt', i, n) ('type', k, n) ('submit', None, None) ('chat', None, n)."""
        if self.review:
            return [("review", 1, 1), ("review", 2, 2)]
        q = self.qs[self.tab]
        k = len(q["options"])
        rows = [("opt", i, i + 1) for i in range(k)]
        nxt = k + 1
        if q["free_text"]:
            rows.append(("type", k, nxt))
            nxt += 1
        if q["multi"]:
            rows.append(("submit", None, None))
        rows.append(("chat", None, nxt))
        return rows

    def answered(self, i: int) -> bool:
        return self.sel[i] is not None if not self.qs[i]["multi"] else bool(self.checked[i])

    def value(self, i: int):
        q = self.qs[i]
        k = len(q["options"])
        if not q["multi"]:
            s = self.sel[i]
            return self.text[i] if s == k else q["options"][s][0]
        out = [q["options"][j][0] for j in sorted(self.checked[i]) if j < k]
        if k in self.checked[i] and self.text[i]:
            out.append(self.text[i])
        return out

    def cursor_row(self):
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor]

    # ---- render
    def lines(self, cols: int) -> list[str]:
        rule = f"{GREY}{'─' * cols}\x1b[39m"
        if self.unparsable:
            return [rule, " Pick a color", "", " ▸ 1. Red", "   2. Green", rule, "   3. Chat about this", "",
                    f"{GREY}Enter to select · ↑/↓ to navigate · Esc to cancel\x1b[39m"]
        cells = []
        for i, q in enumerate(self.qs):
            cells.append((f" {'☒' if self.answered(i) else '☐'} {q['name']} ", self.tab == i))
        cells.append((" ✔ Submit ", self.review))
        head = "\x1b[39m←" + " "
        for text, active in cells:
            head += f"\x1b[38;5;16m\x1b[48;5;153m{text}\x1b[39m\x1b[49m" if active else text
        head += " →"
        if self.bare:
            head = f"\x1b[38;5;16m\x1b[48;5;153m ☐ {self.qs[0]['name']} \x1b[39m\x1b[49m"
        out = [rule, head, ""]
        cur = self.cursor_row()
        if self.review:
            out += ["\x1b[1m\x1b[38;5;231mReview your answers\x1b[0m", ""]
            done = [i for i in range(len(self.qs)) if self.answered(i)]
            if len(done) < len(self.qs):
                out += ["\x1b[38;5;220m⚠\x1b[39m \x1b[38;5;220mSome questions are unanswered\x1b[39m", ""]
            for i in done:
                v = self.value(i)
                out += [f" ● {self.qs[i]['question']}", f"   {GREEN}→ {', '.join(v) if isinstance(v, list) else v}\x1b[39m"]
            if done:
                out.append("")
            for r in self.rows():
                on = r == cur
                label = "Submit answers" if r[1] == 1 else "Cancel"
                out.append(f"{CYAN}❯\x1b[39m {GREY}{r[1]}.\x1b[39m {CYAN}{label}\x1b[39m" if on else f"  {GREY}{r[1]}. \x1b[39m{label}")
            return out
        q = self.qs[self.tab]
        k = len(q["options"])
        multi = q["multi"]
        pre_q = "\x1b[2m│\x1b[0m " if self.qprefix else ""
        out += [f"{pre_q}\x1b[1m\x1b[38;5;231m{q['question']}\x1b[0m", ""]
        for r in self.rows():
            on = r == cur
            pre = f"{CYAN}❯\x1b[39m " if on else "  "
            kind, idx, n = r
            if kind == "opt":
                box = ""
                if multi:
                    box = f"{GREEN}[✔]\x1b[39m " if idx in self.checked[self.tab] else "[ ] "
                out.append(f"{pre}{GREY}{n}.\x1b[39m {box}{q['options'][idx][0]}")
                for dl in q["options"][idx][1].split("\n"):
                    out.append(("         " if multi else "     ") + f"{GREY}{dl}\x1b[39m")
            elif kind == "type":
                typed = self.text[self.tab]
                if multi:
                    box = f"{GREEN}[✔] \x1b[39m" if k in self.checked[self.tab] else "[ ] "
                    out.append(f"{pre}{GREY}{n}.\x1b[39m {box}{typed or 'Type something'}")
                else:
                    out.append(f"{pre}{GREY}{n}.\x1b[39m {typed or 'Type something.'}")
            elif kind == "submit":
                out.append(f"{CYAN}❯\x1b[39m    \x1b[1m{CYAN}Submit\x1b[0m" if on else "     Submit")
            else:  # chat: the rule sits between the last answer row and "Chat about this"
                out += [rule, f"{pre}{n}. Chat about this"]
        foot = f"{GREY}Enter to select · {'↑/↓' if self.one else 'Tab/Arrow keys'} to navigate · " + (
            "ctrl+g to edit in VS Code · " if self.ctrlg else "") + "Esc to cancel\x1b[39m"
        return out + ["", foot]

    # ---- keys
    def finish(self, st: "State", how: str) -> None:
        if how == "submit":
            ans = {self.qs[i]["question"]: self.value(i) for i in range(len(self.qs)) if self.answered(i)}
            st.history.append("● got-menu: " + json.dumps(ans, ensure_ascii=False))
        else:
            st.history.append(f"● menu-{how}")
        st.menu = None

    def go(self, tab: int) -> None:
        self.tab, self.cursor = tab, 0

    def advance(self, st: "State") -> None:
        if self.bare:  # a bare single-question menu has no Review step: the answer ends it
            return self.finish(st, "submit")
        self.go(self.tab + 1)

    def on_type_row(self) -> bool:
        return not self.review and self.cursor_row()[0] == "type"

    def press(self, st: "State", name: str, text: str) -> None:
        n_tabs = len(self.qs) + 1
        if self.unparsable and name != "Escape":
            return
        row = self.cursor_row()
        rows = self.rows()
        if name == "Escape":
            return self.finish(st, "cancelled")
        if name in ("Up", "Down"):
            self.cursor = max(0, min(self.cursor + (1 if name == "Down" else -1), len(rows) - 1))
            if self.on_type_row():
                self.ctrlg = True
        elif name in ("Tab", "BTab", "Left", "Right"):
            if not self.ignore_tabs and not self.bare:
                step = 1 if name in ("Tab", "Right") else -1
                nxt = self.tab + step
                nxt = nxt % n_tabs if name in ("Tab", "BTab") else max(0, min(nxt, n_tabs - 1))
                self.go(nxt)
        elif name == "BSpace":
            if self.on_type_row():
                self.text[self.tab] = self.text[self.tab][:-1]
        elif name == "Enter":
            if self.inert:
                return
            kind, idx, n = row
            if kind == "review":
                return self.finish(st, "submit" if n == 1 else "cancelled")
            q = self.qs[self.tab]
            if kind == "chat":
                return self.finish(st, "chat")
            if kind == "submit":
                return self.go(len(self.qs))
            if q["multi"]:
                if kind == "opt":
                    self.checked[self.tab] ^= {idx}
            elif kind == "opt":
                self.sel[self.tab] = idx
                self.advance(st)
            elif kind == "type" and self.text[self.tab]:
                self.sel[self.tab] = idx
                self.advance(st)
        elif name == "char":
            self.char(st, text)

    def char(self, st: "State", ch: str) -> None:
        row = self.cursor_row()
        if self.char_delay:
            time.sleep(self.char_delay / 1000)
        if row[0] == "type":                       # the text field has focus: everything is text
            if self.drop_text:
                return
            self.text[self.tab] += ch
            if self.qs[self.tab]["multi"]:
                self.checked[self.tab].add(row[1])
            return
        if self.review:
            if ch in "12" and not self.inert:
                self.finish(st, "submit" if ch == "1" else "cancelled")
            return
        q = self.qs[self.tab]
        if self.inert:
            return
        if ch == " " and q["multi"] and row[0] == "opt":
            self.checked[self.tab] ^= {row[1]}
        elif ch.isdigit() and not self.inert:
            hit = [r for r in self.rows() if r[2] == int(ch)]
            if not hit:
                return
            kind, idx, _ = hit[0]
            if kind == "chat":
                self.finish(st, "chat")
            elif kind == "type":
                if q["multi"]:
                    self.checked[self.tab] ^= {idx}
                else:
                    self.cursor = self.rows().index(hit[0])
                    self.ctrlg = True
            elif q["multi"]:
                self.checked[self.tab] ^= {idx}
            else:
                self.sel[self.tab] = idx
                self.advance(st)

    def poll_ctl(self) -> bool:
        """Apply `tab N` / `cursor N` lines from the control file. True if anything changed."""
        if not self.ctl or not os.path.exists(self.ctl):
            return False
        data = open(self.ctl, encoding="utf-8").read()
        if not data.endswith("\n"):
            return False
        os.unlink(self.ctl)
        for line in data.splitlines():
            cmd, _, arg = line.partition(" ")
            if cmd == "tab":
                self.go(int(arg))
            elif cmd == "cursor":
                self.cursor = int(arg)
        return True



class State:
    def __init__(self, args):
        self.draft = args.draft
        self.placeholder = args.placeholder if not args.draft else None
        self.mode = [m[0] for m in MODES].index(args.mode)
        self.unrecognised = args.unrecognised
        self.permission = args.permission
        self.perm_sel = 0
        self.busy = args.busy
        self.no_cycle = args.no_cycle
        self.history: list[str] = ["\x1b[38;5;231m●\x1b[39m fake claude ready"]
        self.keylog = args.keylog
        self.a = args
        self.cu_seen = 0
        self.pastes = 0
        self.menu = Menu(args) if (args.menu or args.menu_spec or args.menu_unparsable) else None
        if self.menu:
            self.history += list(MENU_PROMPT_ECHO)


SLASH_ITEMS = [("/clear", "Clear conversation history"), ("/compact", "Compact conversation"),
               ("/compact-lite", "Compact, lightly"), ("/context", "Show context usage"),
               ("/model", "Set the model"), ("/effort", "Set effort level")]


def menu_items(st: State) -> list[tuple[str, str]]:
    """Slash-menu items for the current draft; exact match first. [] = menu closed."""
    if not st.a.slash_menu or not st.draft.startswith("/") or " " in st.draft:
        return []
    hit = [i for i in SLASH_ITEMS if i[0].startswith(st.draft)]
    return sorted(hit, key=lambda i: i[0] != st.draft)


def visual_lines(text: str, cols: int, wrap: bool = True) -> list[str]:
    if not wrap:
        return [text]
    return textwrap.wrap(text, max(cols - 2, 10), drop_whitespace=True, break_long_words=True) or [""]


def render(st: State) -> None:
    cols, rows = shutil.get_terminal_size((100, 30))
    rule = "─" * cols
    out: list[str] = []
    if st.permission:
        out += [
            " Bash command",
            "   echo hello",
            " Do you want to proceed?",
        ]
        for i, opt in enumerate(PERM_OPTIONS):
            marker = "❯" if i == st.perm_sel else " "
            out.append(f" {marker} {i + 1}. {opt}")
        out.append("")
    if st.busy:
        out.append("\x1b[38;5;246m✻ Working… (5s · ↓ 12 tokens)\x1b[39m")
    if st.menu:
        box = st.menu.lines(cols)
    elif st.unrecognised:
        box = [
            "╭" + "─" * 40 + "╮",
            f"│ > {st.draft:<37} │",
            "╰" + "─" * 40 + "╯",
            "  old style footer",
        ]
    else:
        a = st.a
        if a.title:
            tail = f" {a.title} ─"
            rule_top = "─" * max(cols - len(tail), 4) + tail
        else:
            rule_top = rule
        if a.ghost_line2:
            first = [f"\x1b[39m{CURSOR}{NBSP}", f"  \x1b[2m{a.ghost_line2}\x1b[0m"]
        elif st.draft:
            ls = visual_lines(st.draft, cols, st.a.wrap)
            first = [f"\x1b[39m{CURSOR}{NBSP}{ls[0]}"] + ["  " + l for l in ls[1:]]
        elif st.placeholder:
            ls = visual_lines(st.placeholder, cols, st.a.wrap)
            first = [f"\x1b[39m{CURSOR}{NBSP}\x1b[2m{ls[0]}\x1b[0m"] + [f"  \x1b[2m{l}\x1b[0m" for l in ls[1:]]
        else:
            first = [f"\x1b[39m{CURSOR}{NBSP}"]
        mode_text = MODES[st.mode][1]
        if st.busy:
            mode_text += "\x1b[38;5;246m · esc to interrupt\x1b[39m"
        if a.trailer:
            mode_text += f"\x1b[38;5;246m{a.trailer}\x1b[39m"
        status = [
            "  \x1b[1m\x1b[38;5;87mSonnet 5.5\x1b[0m\x1b[38;5;246m \x1b[1m\x1b[38;5;208m(high)\x1b[0m"
            "\x1b[38;5;246m ┃ fake@box:~/proj\x1b[39m",
            "  \x1b[38;5;246mctx [█░░░░░░░░░] 9%\x1b[39m",
            "  fake-session abc123",
            "  \x1b[38;5;246m7d [██░░░░░░░░] 31% resets Thu 2:00 AM\x1b[39m",
        ]
        status = status[: a.status_rows]
        menu = menu_items(st)
        if menu:
            bottom = [("  \x1b[1m" if i == 0 else "  ") + f"  {name:<16}{desc}\x1b[0m" for i, (name, desc) in enumerate(menu)]
        else:
            bottom = [mode_text]
        notes = [" " * max(cols - len(f) - 2, 0) + f"\x1b[38;5;114m{f}\x1b[39m" for f in a.footer]
        box = [f"\x1b[38;5;244m{rule_top}\x1b[39m", *first, f"\x1b[38;5;244m{rule}\x1b[39m",
               *(status if not menu else []), *bottom, *notes]
    room = max(rows - len(out) - len(box), 0)
    lines = st.history[-room:] if room else []
    if st.a.lag:
        time.sleep(st.a.lag / 1000)
    sys.stdout.write("\x1b[2J\x1b[H")
    # tty.setraw turns off OPOST, so every line needs an explicit CR LF.
    sys.stdout.write("\r\n".join(l + "\x1b[K" for l in lines + out + box))
    sys.stdout.flush()


def tokenize(buf: bytes) -> list[tuple[str, str]]:
    """Split raw input into (token, text); token is a key name or 'char'."""
    toks: list[tuple[str, str]] = []
    i = 0
    while i < len(buf):
        for seq, name in sorted(KEYS.items(), key=lambda kv: -len(kv[0])):
            if buf.startswith(seq, i):
                toks.append((name, ""))
                i += len(seq)
                break
        else:
            # one utf-8 character
            n = 1
            b0 = buf[i]
            if b0 >= 0xF0:
                n = 4
            elif b0 >= 0xE0:
                n = 3
            elif b0 >= 0xC0:
                n = 2
            toks.append(("char", buf[i : i + n].decode("utf-8", errors="ignore")))
            i += n
    return toks


def collapse_pastes(toks: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """--paste-collapse: a run of more than `limit` typed characters from one read becomes one ("paste", text)."""
    if not limit:
        return toks
    out, run = [], []
    for tok in toks + [("end", "")]:
        if tok[0] == "char":
            run.append(tok[1])
            continue
        if len(run) > limit:
            out.append(("paste", "".join(run)))
        else:
            out += [("char", c) for c in run]
        run = []
        if tok[0] != "end":
            out.append(tok)
    return out


def handle(st: State, name: str, text: str) -> bool:
    """Apply one key. Returns False to exit."""
    if st.keylog:
        with open(st.keylog, "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": name, "text": text}) + "\n")
    if name == "C-c":
        return False
    if st.menu:
        st.menu.press(st, name, text)
        return True
    if st.permission:
        choice = None
        if name == "char" and text in "123":
            choice = int(text)
        elif name == "Up":
            st.perm_sel = max(st.perm_sel - 1, 0)
        elif name == "Down":
            st.perm_sel = min(st.perm_sel + 1, 2)
        elif name == "Enter":
            choice = st.perm_sel + 1
        elif name == "Escape":
            choice = 3
        if choice:
            st.permission = False
            st.perm_sel = 0
            st.history.append(f"● permission: {PERM_OUTCOME[choice]}")
        return True
    if name == "BTab":
        if not st.no_cycle:
            st.mode = (st.mode + 1) % len(MODES)
    elif name == "Escape":
        if st.busy:
            st.busy = False
            st.history.append("⎿ Interrupted by user")
    elif name == "C-u":
        st.cu_seen += 1
        if not st.a.ignore_cu and st.cu_seen > st.a.cu_ignore_first:
            cols = shutil.get_terminal_size((100, 30))[0]
            ls = visual_lines(st.draft, cols, st.a.wrap)
            st.draft = " ".join(ls[:-1]) if len(ls) > 1 else ""
        st.placeholder = None
    elif name == "BSpace":
        st.draft = st.draft[:-1]
    elif name == "Enter":
        menu = menu_items(st)
        if menu:
            st.draft = menu[0][0]
        if st.draft:
            st.history.append(f"● got: {st.draft}")
        st.draft = ""
        st.placeholder = None
    elif name == "paste":
        st.pastes += 1
        st.placeholder = None
        st.draft += f"[Pasted text #{st.pastes} +0 lines]"
    elif name == "char":
        if st.a.char_delay:
            time.sleep(st.a.char_delay / 1000)
        st.placeholder = None
        if not st.a.drop_chars:
            st.draft += text
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--draft", default="")
    ap.add_argument("--placeholder", default=None)
    ap.add_argument("--mode", default="default", choices=[m[0] for m in MODES])
    ap.add_argument("--unrecognised", action="store_true")
    ap.add_argument("--permission", action="store_true")
    ap.add_argument("--busy", action="store_true")
    ap.add_argument("--no-cycle", action="store_true")
    ap.add_argument("--keylog", default=None)
    ap.add_argument("--ignore-cu", action="store_true")
    ap.add_argument("--cu-ignore-first", type=int, default=0)
    ap.add_argument("--drop-chars", action="store_true")
    ap.add_argument("--char-delay", type=int, default=0)
    ap.add_argument("--title", default=None)
    ap.add_argument("--footer", action="append", default=[])
    ap.add_argument("--status-rows", type=int, default=3, choices=[2, 3, 4])
    ap.add_argument("--trailer", default="")
    ap.add_argument("--slash-menu", action="store_true")
    ap.add_argument("--lag", type=int, default=0)
    ap.add_argument("--paste-collapse", type=int, default=0)
    ap.add_argument("--wrap", action="store_true")
    ap.add_argument("--ghost-line2", default=None)
    ap.add_argument("--menu", action="store_true")
    ap.add_argument("--menu-spec", default=None)
    ap.add_argument("--menu-tab", type=int, default=0)
    ap.add_argument("--menu-ctl", default=None)
    ap.add_argument("--menu-ignore-tabs", action="store_true")
    ap.add_argument("--menu-inert", action="store_true")
    ap.add_argument("--menu-bare", action="store_true")
    ap.add_argument("--menu-qprefix", action="store_true")
    ap.add_argument("--menu-unparsable", action="store_true")
    ap.add_argument("--menu-drop-text", action="store_true")
    args = ap.parse_args()
    st = State(args)

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        render(st)
        alive = True
        while alive:
            r, _, _ = select.select([fd], [], [], 0.05 if args.menu_ctl else 1.0)
            if not r:
                if st.menu and st.menu.poll_ctl():
                    render(st)
                continue
            buf = os.read(fd, 4096)
            if not buf:
                break
            for name, text in collapse_pastes(tokenize(buf), args.paste_collapse):
                if not handle(st, name, text):
                    alive = False
                    break
            render(st)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\x1b[2J\x1b[H")


if __name__ == "__main__":
    main()
