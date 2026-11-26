"""Parse a Claude Code pane: the input box (draft, placeholder, mode line) and cleaned scrollback lines.

Claude Code's chrome is not a stable API; anything that does not match the expected shape is
`recognised=False` and callers refuse to act (fail closed, never guess).
Shape (real captures in tests/fixtures): the box is bounded by the last two rule lines; line 1
is `❯` + one separator (NBSP) + draft; ghost/placeholder text is SGR dim; the mode line is the
row below the box carrying the mode text.
"""
import re
from dataclasses import dataclass, field

from clarvis_mcp import identity, tmux
from clarvis_mcp.errors import ClarvisError

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[^\[\]]")
_TOKEN = re.compile(r"(?P<sgr>\x1b\[[0-9;]*m)|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[^\[\]]|(?P<ch>.)", re.DOTALL)
_MODE_LINE = re.compile(r"shift\+tab|\? for shortcuts|^[⏵⏸]")
_MODEL = re.compile(r"Opus|Sonnet|Haiku|Fable")
_QUESTION = re.compile(r"^\s*(Do you want|Would you like)\b")
_OPTION = re.compile(r"^\s*(?:[❯>]\s*)?\d+\.\s+\S")
_BOX_CHARS = re.compile(r"^[─-▟▐▛▜▝▀✳✢✶✻✽⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏\s]+$")
_RULE_MIN_LEN, _RULE_MIN_RATIO = 10, 0.6


@dataclass
class Box:
    recognised: bool = False
    draft: str = ""
    is_placeholder: bool = False
    mode_line: str | None = None
    below: list[str] = field(default_factory=list)  # non-blank plain rows under the box
    plain: str = ""  # the whole capture without escapes


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _is_rule(raw: str) -> bool:
    plain = strip_ansi(raw).strip()
    return len(plain) >= _RULE_MIN_LEN and plain.count("─") / len(plain) >= _RULE_MIN_RATIO


def _chars(raw: str) -> list[tuple[str, bool]]:
    """(char, dim) per visible character."""
    out, dim = [], False
    for m in _TOKEN.finditer(raw):
        if m.group("sgr"):
            parts = m.group("sgr")[2:-1].split(";") or ["0"]
            for p in parts:
                if p in ("", "0", "22"):
                    dim = False
                elif p == "2":
                    dim = True
        elif m.group("ch"):
            out.append((m.group("ch"), dim))
    return out


def parse_input_box(ansi: str) -> Box:
    box = Box(plain=strip_ansi(ansi))
    lines = ansi.split("\n")
    rules = [i for i, l in enumerate(lines) if _is_rule(l)]
    if len(rules) < 2:
        return box
    top, bottom = rules[-2], rules[-1]
    inner = lines[top + 1 : bottom]
    if not inner:
        return box
    first = _chars(inner[0])
    if not first or first[0][0] != "❯":
        return box
    rest = first[1:]
    if rest and rest[0][0] in (" ", "\xa0"):
        rest = rest[1:]
    texts = ["".join(c for c, _ in rest).rstrip()]
    ghost = bool(rest) and rest[0][1]
    for l in inner[1:]:
        cs = _chars(l)
        if "".join(c for c, _ in cs).startswith("  "):
            cs = cs[2:]
        texts.append("".join(c for c, _ in cs).rstrip())
        ghost = ghost or (bool(cs) and cs[0][1])
    box.draft = "\n".join(texts).strip()
    box.is_placeholder = ghost and bool(box.draft)
    box.below = [p for p in (strip_ansi(l).strip() for l in lines[bottom + 1 :]) if p]
    box.mode_line = next((p for p in box.below if _MODE_LINE.search(p)), None)
    box.recognised = True
    return box


async def read_box(window) -> Box:
    """Capture a tab and parse its box; refuse anything that is not a recognised Claude pane."""
    if not identity.is_claude_pane(window):
        raise ClarvisError(f"tab {window.index} ({window.name}) is not a Claude pane")
    box = parse_input_box(await tmux.capture_styled(window.index))
    if not box.recognised:
        raise unrecognised(window, box)
    return box


def unrecognised(window, box: Box) -> ClarvisError:
    """The refusal for a pane with no input box: a question menu is named as one, anything else is an unknown layout."""
    from clarvis_mcp import menu  # lazy: menu imports this module
    if menu.parse_menu(box.plain, box.plain) or menu.footer_line(box.plain):
        return ClarvisError(f"tab {window.index} ({window.name}): a question menu is up; "
                           "use choose_option, menu_next, menu_submit or interrupt")
    return ClarvisError(f"tab {window.index} ({window.name}): input box layout not recognised")


def is_busy(box: Box) -> bool:
    return "esc to interrupt" in "\n".join(box.plain.rstrip().splitlines()[-15:])


def model_line(box: Box) -> str | None:
    return next((p for p in box.below if _MODEL.search(p)), None)


def parse_permission(plain: str) -> tuple[str, list[str]] | None:
    """(prompt text, option lines) of the last permission question on screen, else None."""
    lines = plain.splitlines()
    qs = [i for i, l in enumerate(lines) if _QUESTION.match(l)]
    if not qs:
        return None
    q = qs[-1]
    options = []
    for l in lines[q + 1 :]:
        if _OPTION.match(l):
            options.append(re.sub(r"^[❯>]\s*", "", l.strip()))
        elif options or _is_rule(l):
            break
    if len(options) < 2:
        return None
    start = q
    while start > 0 and q - start < 8 and lines[start - 1].strip():
        start -= 1
    return "\n".join(l.strip() for l in lines[start : q + 1]), options


def clean_lines(raw: str) -> str:
    """Strip escapes, box/spinner chrome, status rows and banners; collapse blank runs."""
    kept, prev_blank = [], False
    for line in strip_ansi(raw).splitlines():
        s = line.strip()
        if not s:
            if not prev_blank:
                kept.append("")
            prev_blank = True
            continue
        if not s.startswith(("❯", "●")):
            if _BOX_CHARS.match(s) or s.startswith(("⏵⏵", "⏸")) or "Claude Code v" in s or "Claude Max" in s:
                continue
        kept.append(line.rstrip())
        prev_blank = False
    return "\n".join(kept)
