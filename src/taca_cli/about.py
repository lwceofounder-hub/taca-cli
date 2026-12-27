"""/about — who built taca: the creator, a photo, and two link buttons.

Zero image dependencies (py3.9 runtime constraint): the bundled photo
(`src/taca_cli/assets/me.jpg`, with `~/Downloads/me.jpg` as a fallback)
is decoded through the platform `sips` (macOS) into a small 24-bit BMP
and hand-parsed here, then rendered as truecolor half-block ANSI art —
prompt_toolkit's ANSI parser understands SGR 38;2/48;2, colors and all.

The buttons are OSC 8 terminal hyperlinks. Inside the full-screen
prompt_toolkit app they MUST ride an \\001..\\002 span: the ANSI parser
turns those into ZeroWidthEscape fragments and the renderer re-emits
them raw to the terminal (the parser itself would otherwise mangle
`\x1b]8;;…` into literal text). Under a plain console (one-shot mode)
the raw sequences go straight out instead; over a non-tty pipe the
escapes are stripped so the block stays readable text.
"""
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

CREATOR_LINE = "Created by - Mr. Aye Chan Aung Thwin. (ACAT - TACA)"
GITHUB_URL = "https://ayechanaungthwin.github.io"
COFFEE_URL = "https://buymeacoffee.com/ayechanaungthwin"
GITHUB_LABEL = "Github"
COFFEE_LABEL = "Buy me a coffee"

# photo rendering: a small direct-resample portrait (36 px wide → 27 lines
# of half-block art). Reverted from a denser 64-col supersampled grid — the
# user preferred the original crisper look.
# Apple_Terminal (v470) ignores OSC 8 entirely: there the printed button
# cannot be made clickable by ANY terminal text. The escape hatch is action,
# not hyperlink: `/about github` and `/about coffee` open the link directly.
OPEN_HINT = "type /about github · /about coffee to open"

_ANSI_ALL_RE = re.compile(
    r"\x1b\[[0-9;]*[a-zA-Z]"             # CSI SGR etc.
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC … BEL or ST
    r"|[\x01\x02]")                      # ZeroWidthEscape wraps in alt mode

def photo_path() -> Optional[Path]:
    """Bundled asset first, the user's ~/Downloads/me.jpg as fallback."""
    bundled = Path(__file__).parent / "assets" / "me.jpg"
    if bundled.is_file():
        return bundled
    fallback = Path.home() / "Downloads" / "me.jpg"
    return fallback if fallback.is_file() else None


def _decode_bmp(data: bytes) -> Optional[List[List[Tuple[int, int, int]]]]:
    """Parse a 24-bit uncompressed BMP into rows of (r, g, b), top-down."""
    if data[:2] != b"BM" or len(data) < 58:
        return None
    try:
        dib_len = struct.unpack("<I", data[14:18])[0]
        w, h = struct.unpack("<ii", data[18:26])
        bpp = struct.unpack("<H", data[28:30])[0]
        compression = struct.unpack("<I", data[30:34])[0]
    except struct.error:
        return None
    if bpp != 24 or compression != 0 or w <= 0 or h == 0:
        return None
    bottom_up = h > 0
    height = abs(h)
    row_size = ((w * 3 + 3) // 4) * 4  # rows pad to 4-byte boundaries
    offset = 14 + dib_len
    if offset + row_size * height > len(data):
        return None
    rows: List[Optional[List[Tuple[int, int, int]]]] = [None] * height
    try:
        for stored in range(height):
            y = (height - 1 - stored) if bottom_up else stored
            row: List[Tuple[int, int, int]] = []
            base = offset + stored * row_size
            for x in range(w):
                i = base + x * 3
                row.append((data[i + 2], data[i + 1], data[i]))  # BGR → RGB
            rows[y] = row
    except IndexError:
        return None
    if any(r is None for r in rows):
        return None
    return rows


def _photo_rows() -> Optional[List[List[Tuple[int, int, int]]]]:
    """Photo → small BMP via sips (macOS built-in) → parsed RGB rows."""
    src = photo_path()
    if src is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bmp = os.path.join(tmp, "me.bmp")
            result = subprocess.run(
                ["sips", "-s", "format", "bmp", "--resampleWidth", "36",
                 str(src), "--out", bmp],
                capture_output=True, timeout=10)
            if result.returncode != 0:
                return None
            return _decode_bmp(Path(bmp).read_bytes())
    except (OSError, subprocess.SubprocessError):
        return None  # no sips (e.g. Linux) or a decode hiccup: skip the photo


def half_block_art(rows: Optional[List[List[Tuple[int, int, int]]]]) -> Optional[str]:
    """Truecolor half-block art: '▀' per cell, top pixel as fg, bottom as bg."""
    if not rows:
        return None
    lines = []
    for pair in range(0, len(rows), 2):
        top = rows[pair]
        bottom = rows[pair + 1] if pair + 1 < len(rows) else None
        cells: List[str] = []
        for x in range(len(top)):
            tr, tg, tb = top[x]
            br, bg, bb = bottom[x] if bottom else (0, 0, 0)
            cells.append("\x1b[38;2;%d;%d;%d;48;2;%d;%d;%dm▀"
                         % (tr, tg, tb, br, bg, bb))
        cells.append("\x1b[0m")
        lines.append("".join(cells))
    return "\n".join(lines) if lines else None


def _button(url: str, label: str, alt: bool) -> str:
    """One OSC 8 hyperlink button. alt=True: the OSC parts ride \\001..\\002
    so prompt_toolkit's ANSIPARSE turns them into ZeroWidthEscape fragments
    (raw to the terminal) while the label stays visible text."""
    open_seq = "\x1b]8;;%s\x07" % url
    close_seq = "\x1b]8;;\x07"
    if alt:
        open_seq, close_seq = "\x01" + open_seq + "\x02", "\x01" + close_seq + "\x02"
    return "%s[ %s ]%s" % (open_seq, label, close_seq)


def render_about(alt: bool = True) -> str:
    """The whole /about block: photo, creator line, two labeled buttons."""
    parts = []
    art = half_block_art(_photo_rows())
    if art:
        parts.append(art)
    parts.append(CREATOR_LINE)
    parts.append(" ".join([
        _button(GITHUB_URL, GITHUB_LABEL, alt),
        _button(COFFEE_URL, COFFEE_LABEL, alt),
    ]))
    # one dim line of always-true help — Apple Terminal (and every terminal
    # without OSC 8) cannot make printed text clickable at all
    parts.append("\x1b[90m( " + OPEN_HINT + " )\x1b[0m")
    return "\n".join(parts)


def open_link(which: str) -> str:
    """Open one of the /about links in the system browser. The always-works
    path for terminals without OSC 8 clickability."""
    import webbrowser
    url = GITHUB_URL if which in ("github", "gh", "site") else COFFEE_URL
    return ("opened %s" % which) if webbrowser.open(url, new=1, autoraise=True) \
        else ("could not open a browser — " + url)


def print_about(console) -> None:
    """Emit the /about block through the right channel for this context."""
    from .debuglog import dlog
    sink = getattr(console, "file", None)
    alt = sink is not None and hasattr(sink, "truncate_to")  # the REPL LogSink
    block = render_about(alt=alt)
    try:
        if alt:
            sink.write("\n" + block + "\n\n")
            return
        if sys.stdout.isatty():
            print("\n" + block + "\n")
            return
        print("\n" + _ANSI_ALL_RE.sub("", block) + "\n")
    except Exception as exc:
        dlog("about", "render failed: %r" % (exc,))
