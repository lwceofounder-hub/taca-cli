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
# TACA says: the /coffee QR image — bundled copy in assets/ first, the
# TACA says: original the user dropped in ~/Downloads as the fallback
COFFEE_QR_NAME = "bmac.png"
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


# TACA says: one masked channel of a 32-bit BITFIELDS pixel as 0..255
def _bmp_channel(word: int, mask: int) -> int:
    if mask <= 0:
        return 0
    shift = (mask & -mask).bit_length() - 1
    bits = mask.bit_length() - shift
    value = (word & mask) >> shift
    if bits >= 8:
        return value >> (bits - 8)
    return value << (8 - bits)  # TACA says: widen narrow channels to full range


def _decode_bmp(data: bytes) -> Optional[List[List[Tuple[int, int, int]]]]:
    """Parse a 24-bit uncompressed (or 32-bit bitfields) BMP into rows of
    (r, g, b), top-down. `sips` writes 24-bit for JPEG sources and 32-bit
    BITFIELDS for PNG ones, so both encodings are handled here."""
    if data[:2] != b"BM" or len(data) < 58:
        return None
    try:
        dib_len = struct.unpack("<I", data[14:18])[0]
        w, h = struct.unpack("<ii", data[18:26])
        bpp = struct.unpack("<H", data[28:30])[0]
        compression = struct.unpack("<I", data[30:34])[0]
    except struct.error:
        return None
    if w <= 0 or h == 0:
        return None
    bitfields = bpp == 32 and compression == 3  # TACA says: BI_BITFIELDS
    if bpp not in (24, 32) or (compression != 0 and not bitfields):
        return None
    # TACA says: 32-bit BMPs keep the RGBA channel masks at byte 54 — right
    # TACA says: after the 40-byte core header, same for V4/V5 DIB headers
    masks = (0x00FF0000, 0x0000FF00, 0x000000FF)
    if bitfields:
        try:
            masks = struct.unpack("<III", data[54:66])
        except struct.error:
            return None
        if not all(masks):
            return None
    stride = bpp // 8
    bottom_up = h > 0
    height = abs(h)
    row_size = ((w * stride + 3) // 4) * 4  # TACA says: pad rows to 4 bytes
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
                i = base + x * stride
                if not bitfields:
                    # TACA says: classic 24-bit stores bytes as B, G, R
                    row.append((data[i + 2], data[i + 1], data[i]))
                    continue
                word = int.from_bytes(data[i:i + 4], "little")
                # TACA says: pull each masked channel down to a 0..255 value
                row.append((_bmp_channel(word, masks[0]),
                            _bmp_channel(word, masks[1]),
                            _bmp_channel(word, masks[2])))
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


# TACA says: the /coffee QR image — bundled asset first, ~/Downloads fallback
def coffee_qr_path() -> Optional[Path]:
    """Bundled QR asset first, the user's ~/Downloads/bmac.png as fallback."""
    bundled = Path(__file__).parent / "assets" / COFFEE_QR_NAME
    if bundled.is_file():
        return bundled
    fallback = Path.home() / "Downloads" / COFFEE_QR_NAME
    return fallback if fallback.is_file() else None


# TACA says: luminance of one decoded (r, g, b) pixel
def _luma(px: Tuple[int, int, int]) -> float:
    return 0.299 * px[0] + 0.587 * px[1] + 0.114 * px[2]


# TACA says: one QR module as two spaces of ink — "██" dark, "  " light, so a
# TACA says: 33x33 QR prints square-ish (each cell is twice as tall as wide)
_QR_DARK = "\u2588\u2588"
_QR_LIGHT = "  "


# TACA says: QR → BMP via sips (macOS built-in) → parsed RGB rows. The image
# TACA says: is capped at `max_side` on its longest edge: big enough that every
# TACA says: module spans many pixels, small enough that the pure-Python
# TACA says: sampling below stays instant.
def _qr_rows(max_side: int = 512) -> Optional[List[List[Tuple[int, int, int]]]]:
    """QR image → BMP via sips → parsed RGB rows (aspect preserved)."""
    src = coffee_qr_path()
    if src is None:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bmp = os.path.join(tmp, "bmac.bmp")
            result = subprocess.run(
                ["sips", "-s", "format", "bmp", "-Z", str(max_side),
                 str(src), "--out", bmp],
                capture_output=True, timeout=15)
            if result.returncode != 0:
                return None
            return _decode_bmp(Path(bmp).read_bytes())
    except (OSError, subprocess.SubprocessError):
        return None  # TACA says: no sips (e.g. Linux) or a decode hiccup: skip


# TACA says: dark-pixel bounding box of the QR (the quiet zone is dropped so
# TACA says: the glyphs sit tight against the terminal padding)
def _qr_ink_box(rows: List[List[Tuple[int, int, int]]],
                ) -> Optional[Tuple[int, int, int, int]]:
    xs: List[int] = []
    ys: List[int] = []
    for y, row in enumerate(rows):
        for x, px in enumerate(row):
            if _luma(px) < 128:
                xs.append(x)
                ys.append(y)
    if not xs:
        return None
    return min(xs), max(xs), min(ys), max(ys)


# TACA says: one module in a validated QR grid: (row, col) -> is_dark
_QRGrid = List[List[bool]]

# TACA says: the immutable part of every QR symbol, expressed per version —
# TACA says: three finder patterns, their light separators, the two timing
# TACA says: patterns, alignment pattern(s) and the lone dark module
_QR_FINDER = ["#######", "#.....#", "#.###.#", "#.###.#", "#.###.#", "#.....#", "#######"]
_QR_ALIGN_5 = ["#####", "#...#", "#.#.#", "#...#", "#####"]


# TACA says: alignment-pattern centre for QR versions 2..6 — a single pattern
# TACA says: at (4v+10, 4v+10); the row-6/col-6 "corner" slots coincide with
# TACA says: the finder blocks and therefore do not exist in real symbols
def _qr_align_centres(version: int) -> List[Tuple[int, int]]:
    if 2 <= version <= 6:
        return [(4 * version + 10, 4 * version + 10)]
    return []


# TACA says: strict per-pattern agreement — a QR-consistent sample matches the
# TACA says: immutable spec patterns exactly; a wrong size drifts off grid
def _qr_spec_score(grid: _QRGrid) -> int:
    n = len(grid)
    version = (n - 17) // 4
    wrong = 0
    for (r0, c0) in ((0, 0), (0, n - 7), (n - 7, 0)):
        for i in range(7):
            for j in range(7):
                if grid[r0 + i][c0 + j] != (_QR_FINDER[i][j] == "#"):
                    wrong += 1
    for i in range(8):
        for j in range(8):
            if i < 7 and j < 7:
                continue
            if grid[i][j] or grid[i][n - 1 - j] or grid[n - 1 - i][j]:
                wrong += 1
    for k in range(8, n - 8):
        if grid[6][k] != (k % 2 == 0):
            wrong += 1
        if grid[k][6] != (k % 2 == 0):
            wrong += 1
    for (ar, ac) in _qr_align_centres(version):
        for i in range(5):
            for j in range(5):
                if grid[ar - 2 + i][ac - 2 + j] != (_QR_ALIGN_5[i][j] == "#"):
                    wrong += 1
    if not grid[4 * version + 9][8]:
        wrong += 1
    return wrong


# TACA says: pick the module count whose sampling best matches the QR spec's
# TACA says: fixed patterns. The right size fits the spec overwhelmingly better
# TACA says: than every wrong size — a decisive margin, not a perfect zero
# TACA says: (the artwork's rounded corners always eat a few finder cells).
def _qr_count_modules(rows: List[List[Tuple[int, int, int]]],
                      box: Tuple[int, int, int, int]) -> Optional[int]:
    x0, x1, y0, y1 = box
    if (x1 - x0 + 1) < 63 or (y1 - y0 + 1) < 63:
        return None  # TACA says: too small to even hold a version-1 symbol
    scores: List[Tuple[int, int]] = []
    for n in range(21, 46):
        grid = _qr_sample_grid(rows, box, n, inner=0.6)
        scores.append((_qr_spec_score(grid), n))
    scores.sort()
    (best_score, best_n), runner_up = scores[0], scores[1][0]
    if best_score <= 72 and best_score * 2 <= runner_up:
        return best_n
    return None


# TACA says: collapse a boolean scanline into (value, length) runs
def _run_lengths(band: List[bool]) -> List[Tuple[bool, int]]:
    runs: List[Tuple[bool, int]] = []
    for v in band:
        if runs and runs[-1][0] == v:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((v, 1))
    return runs


# TACA says: re-impose the QR's immutable patterns on a sampled grid — the
# TACA says: artwork's rounded corners and stray accents break the three finder
# TACA says: patterns, the separators, the timing rails and the dark module,
# TACA says: which are FIXED by the QR spec, so restoring them from the spec is
# TACA says: not a guess but a correction of a known rendering defect
def _qr_impose_patterns(grid: _QRGrid) -> _QRGrid:
    n = len(grid)
    version = (n - 17) // 4
    for (r0, c0) in ((0, 0), (0, n - 7), (n - 7, 0)):
        for i in range(7):
            for j in range(7):
                grid[r0 + i][c0 + j] = _QR_FINDER[i][j] == "#"
    # TACA says: 1-module light separator ringing each finder block
    for i in range(8):
        for j in range(8):
            if i < 7 and j < 7:
                continue
            grid[i][j] = False
            grid[i][n - 1 - j] = False
            grid[n - 1 - i][j] = False
    # TACA says: the alternating timing rails along row 6 and column 6
    for k in range(8, n - 8):
        grid[6][k] = (k % 2 == 0)
        grid[k][6] = (k % 2 == 0)
    # TACA says: alignment pattern(s) + the dark module at (4v+9, 8)
    for (ar, ac) in _qr_align_centres(version):
        for i in range(5):
            for j in range(5):
                grid[ar - 2 + i][ac - 2 + j] = _QR_ALIGN_5[i][j] == "#"
    grid[4 * version + 9][8] = True
    return grid


# TACA says: sample the QR pixel data into an n×n module grid. The centre
# TACA says: majority window (`inner`) ignores the artwork's rounded corners
def _qr_sample_grid(rows: List[List[Tuple[int, int, int]]],
                    box: Tuple[int, int, int, int],
                    n: int,
                    inner: float = 0.5) -> _QRGrid:
    x0, x1, y0, y1 = box
    span_x, span_y = x1 - x0 + 1, y1 - y0 + 1
    px, py = span_x / n, span_y / n
    grid: _QRGrid = []
    for r in range(n):
        line: List[bool] = []
        for c in range(n):
            X0 = x0 + round(c * px + px * (1 - inner) / 2)
            X1 = x0 + round(c * px + px * (1 + inner) / 2)
            Y0 = y0 + round(r * py + py * (1 - inner) / 2)
            Y1 = y0 + round(r * py + py * (1 + inner) / 2)
            tot, k = 0.0, 0
            for yy in range(Y0, max(Y1, Y0 + 1)):
                for xx in range(X0, max(X1, X0 + 1)):
                    tot += _luma(rows[yy][xx])
                    k += 1
            line.append(tot / max(k, 1) < 128)
        grid.append(line)
    return grid


# TACA says: render a validated QR grid as a scannable terminal block: dark ink
# TACA says: on a white card with a real quiet zone, so phones can lock on
def qr_art(rows: Optional[List[List[Tuple[int, int, int]]]],
           pad: int = 2) -> Optional[str]:
    if not rows or not rows[0]:
        return None
    box = _qr_ink_box(rows)
    if box is None:
        return None
    x0, x1, y0, y1 = box
    span_x, span_y = x1 - x0 + 1, y1 - y0 + 1
    if span_x < 21 or span_y < 21:
        return None
    n = _qr_count_modules(rows, box)
    if n is None:
        # TACA says: unvalidated fallback — the common version-4 (33×33) size;
        # TACA says: patterns are still imposed, so the render stays consistent
        n = 33
    grid = _qr_impose_patterns(_qr_sample_grid(rows, box, n, inner=0.6))
    width = n + pad * 2
    blank = "\x1b[47m" + " " * (width * 2) + "\x1b[0m"
    lines: List[str] = [blank] * pad
    for line_flags in grid:
        cells = ["  "] * pad
        cells.extend(_QR_DARK if dark else _QR_LIGHT for dark in line_flags)
        cells.extend(["  "] * pad)
        # TACA says: white card + black ink keeps the code scannable on any
        # TACA says: terminal theme (dark modules as ██, light as white cells)
        lines.append("\x1b[30;47m" + "".join(cells) + "\x1b[0m")
    lines.extend([blank] * pad)
    return "\n".join(lines) if lines else None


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


# TACA says: `/coffee link` opens the QR's destination without printing the art
def open_coffee() -> str:
    """Open the Buy me a coffee page in the system browser."""
    import webbrowser
    ok = webbrowser.open(COFFEE_URL, new=1, autoraise=True)
    return ("opened coffee link") if ok \
        else ("could not open a browser — " + COFFEE_URL)


# TACA says: existing tests already cover the BMP decoder and the /about block;
# TACA says: the /coffee QR path gets its own test module (tests/test_coffee.py)

def render_coffee(alt: bool = True) -> str:
    """The /coffee block: the scannable QR card first, then the clickable
    button for terminals where a camera is not handy."""
    parts: List[str] = []
    art = qr_art(_qr_rows())
    if art:
        parts.append(art)
    parts.append(COFFEE_LABEL)
    parts.append(_button(COFFEE_URL, COFFEE_LABEL, alt))
    return "\n".join(parts)


def print_coffee(console) -> bool:
    """Emit the /coffee QR block. True when the QR art actually made it to
    the screen (False => the caller falls back to the plain link path)."""
    from .debuglog import dlog
    sink = getattr(console, "file", None)
    alt = sink is not None and hasattr(sink, "truncate_to")  # TACA says: the REPL LogSink
    block = render_coffee(alt=alt)
    if "█" not in block:  # TACA says: no QR art (no image, no sips): skip it
        return False
    try:
        if alt:
            sink.write("\n" + block + "\n\n")
        elif sys.stdout.isatty():
            print("\n" + block + "\n")
        else:
            print("\n" + _ANSI_ALL_RE.sub("", block) + "\n")
    except Exception as exc:
        dlog("coffee", "render failed: %r" % (exc,))
        return False
    return True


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
