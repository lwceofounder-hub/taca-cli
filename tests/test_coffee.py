# TACA says: /coffee QR path — module-count validation, pattern imposition,
# TACA says: terminal rendering and the /coffee slash wiring.
import io

import pytest

from taca_cli import about as about_mod
from taca_cli.cli import INSTANT_SLASH, SLASH_COMMANDS

# TACA says: the artwork carries rounded corners + accent styling, so the
# TACA says: sampled grid never matches the spec patterns perfectly; the
# TACA says: validator must tolerate that while still rejecting wrong sizes
MAX_TOLERATED_MISMATCH = 72


def _sampled(n: int, inner: float = 0.6):
    rows = about_mod._qr_rows()
    if rows is None:
        pytest.skip("QR image or sips unavailable on this machine")
    box = about_mod._qr_ink_box(rows)
    return about_mod._qr_sample_grid(rows, box, n, inner=inner)


def test_qr_image_available():
    """Bundled asset exists (with ~/Downloads as the documented fallback)."""
    path = about_mod.coffee_qr_path()
    assert path is not None and path.is_file()


def test_module_count_validation_picks_a_real_qr_size():
    """The spec-pattern validator locks onto a valid module count."""
    n = about_mod._qr_count_modules(
        about_mod._qr_rows(), about_mod._qr_ink_box(about_mod._qr_rows()))
    assert n is not None
    assert n in (21, 25, 29, 33, 37, 41, 45)


def test_sampled_grid_is_decisively_qr_shaped():
    """Right size ≈ spec patterns; every wrong size drifts far off."""
    scores = sorted(
        (about_mod._qr_spec_score(_sampled(n)), n) for n in range(21, 46))
    best_score, best_n = scores[0]
    runner = scores[1][0]
    assert best_n in (21, 25, 29, 33, 37, 41, 45)
    assert best_score <= MAX_TOLERATED_MISMATCH
    assert best_score * 2 <= runner  # TACA says: decisive margin, no lucky guess


def test_imposed_patterns_are_exact_spec():
    """After imposition the immutable QR patterns are perfect by construction."""
    grid = about_mod._qr_impose_patterns(_sampled(33))
    n = len(grid)
    assert about_mod._qr_spec_score(grid) == 0
    # TACA says: spot-check the finder eye, timing rail and dark module
    assert [bool(v) for v in grid[0][:7]] == [c == "#" for c in "#######"]
    assert [bool(v) for v in grid[6][8:12]] == [True, False, True, False]
    assert grid[4 * 4 + 9][8] is True  # TACA says: the dark module
    assert n == 33


def test_qr_art_renders_scannable_card():
    """Even-size ink cells on a white card, wider than tall, with quiet zone."""
    art = about_mod.qr_art(about_mod._qr_rows())
    assert art is not None
    plain = about_mod._ANSI_ALL_RE.sub("", art).split("\n")
    assert len(plain) >= 21 + 4  # TACA says: at least a v1 symbol + quiet zone
    width = len(plain[0])
    assert width % 2 == 0
    for line in plain:
        assert len(line) == width
        assert all(ch in " \u2588" for ch in line)
    # TACA says: the quiet zone is real whitespace on every edge
    assert set(plain[0]) == {" "}
    assert set(plain[-1]) == {" "}
    assert all(line.startswith("  ") and line.endswith("  ") for line in plain)
    # TACA says: black ink rides an explicit SGR pair (theme-proof card)
    assert "\x1b[30;47m" in art and "\x1b[47m" in art


def test_render_coffee_shows_qr_before_button():
    block = about_mod.render_coffee(alt=False)
    plain = about_mod._ANSI_ALL_RE.sub("", block)
    assert "\u2588" in plain  # TACA says: the QR ink is on screen
    assert "[ Buy me a coffee ]" in plain
    assert plain.index("\u2588") < plain.index("[ Buy me a coffee ]")
    # TACA says: the URL itself never prints as visible text
    assert about_mod.COFFEE_URL not in plain


def test_print_coffee_reports_whether_art_landed():
    from rich.console import Console
    # TACA says: art available => printed and reported True; else fallback False
    art_available = about_mod.qr_art(about_mod._qr_rows()) is not None
    printed = about_mod.print_coffee(
        Console(file=io.StringIO(), force_terminal=True))
    assert printed is art_available


def test_coffee_registered_as_instant_slash():
    assert "/coffee" in SLASH_COMMANDS
    assert "/coffee" in INSTANT_SLASH


def test_coffee_link_subcommand_opens_browser(monkeypatch):
    """`/coffee link` skips the QR art and opens the page in the browser."""
    import io as _io
    from types import SimpleNamespace as NS
    from rich.console import Console
    from taca_cli import cli as cl
    from taca_cli import about as _about

    seen = {"n": 0}
    monkeypatch.setattr(_about, "open_coffee", lambda: "opened coffee link")
    monkeypatch.setattr(_about, "open_link", lambda which: seen.__setitem__("n", seen["n"] + 1))
    monkeypatch.setattr(_about, "print_coffee", lambda console: (_ for _ in ()).throw(
        AssertionError("QR art must not print for /coffee link")))

    console = Console(file=_io.StringIO(), force_terminal=True, width=200)
    assert cl._handle_slash(NS(console=None), NS(), "/coffee link", console=console) is False
    out = _about._ANSI_ALL_RE.sub("", console.file.getvalue())
    assert "opened coffee link" in out
    assert seen["n"] == 0  # TACA says: the art path never ran
    assert "\u2588" not in out  # TACA says: no QR ink on a /coffee link


def test_open_coffee_opens_the_coffee_url(monkeypatch):
    """`open_coffee` routes the COFFEE_URL through the system browser."""
    import webbrowser
    seen = {}
    monkeypatch.setattr(webbrowser, "open",
                        lambda url, new=0, autoraise=False: seen.update(url=url) or True)
    assert about_mod.open_coffee() == "opened coffee link"
    assert seen["url"] == about_mod.COFFEE_URL


def test_coffee_qr_path_falls_back_to_downloads(monkeypatch, tmp_path):
    from pathlib import Path
    # TACA says: hide the bundled asset so the ~/Downloads fallback kicks in
    monkeypatch.setattr(about_mod, "__file__", str(tmp_path / "nope.py"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / about_mod.COFFEE_QR_NAME).write_bytes(b"stub")
    assert about_mod.coffee_qr_path() == downloads / about_mod.COFFEE_QR_NAME


def test_decode_bmp_handles_32bit_bitfields():
    """`sips` writes 32-bit BITFIELDS BMPs for PNG sources — must decode."""
    import struct
    w = h = 2
    # TACA says: four RGBA pixels, stored little-endian BGRA per dword
    body = bytes([
        0xFF, 0x00, 0x00, 0xFF,  # TACA says: blue  (B, G, R, 0)
        0x00, 0xFF, 0x00, 0xFF,  # TACA says: green
        0x00, 0x00, 0xFF, 0xFF,  # TACA says: red
        0xFF, 0xFF, 0xFF, 0xFF,  # TACA says: white
    ])
    # TACA says: a real V5 DIB is 124 bytes: 40-byte core + 12 mask bytes +
    # TACA says: 72 bytes of V5 fields — pad so 14+dib_len lands on the pixels
    dib = (struct.pack("<IiiHHIIiiII", 124, w, -h, 1, 32, 3, len(body),
                       0, 0, 0, 0)
           + struct.pack("<III", 0x00FF0000, 0x0000FF00, 0x000000FF)
           + bytes(72))
    data = (b"BM" + struct.pack("<I", 14 + len(dib) + len(body))
            + b"\0\0\0\0" + struct.pack("<I", 14 + len(dib)) + dib + body)
    rows = about_mod._decode_bmp(data)
    assert rows is not None
    assert rows[0] == [(0, 0, 255), (0, 255, 0)]
    assert rows[1] == [(255, 0, 0), (255, 255, 255)]
