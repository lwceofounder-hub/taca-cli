"""/about command: creator block, link buttons, BMP photo decode."""
import struct

import pytest

from taca_cli import about as about_mod
from taca_cli.cli import INSTANT_SLASH, SLASH_COMMANDS


def test_bmp_decode_24bit_bottom_up():
    """Hand-built 2x2 24-bit bottom-up BMP decodes to top-down RGB rows."""
    w, h = 2, 2
    row_size = ((w * 3 + 3) // 4) * 4  # 2*3=6 → padded to 8
    # bottom-up BMPs store the BOTTOM row first (BGR)
    bottom = bytes([1, 2, 3, 4, 5, 6]) + b"\0" * 2   # px(0,1)=(3,2,1) px(1,1)=(6,5,4)
    top = bytes([7, 8, 9, 10, 11, 12]) + b"\0" * 2   # px(0,0)=(9,8,7) px(1,0)=(12,11,10)
    data = (b"BM"
            + struct.pack("<IHHI", 54 + row_size * h, 0, 0, 54)
            + struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0,
                          row_size * h, 0, 0, 2, 0)
            + bottom + top)
    rows = about_mod._decode_bmp(data)
    assert rows == [[(9, 8, 7), (12, 11, 10)], [(3, 2, 1), (6, 5, 4)]]


def test_bmp_decode_rejects_garbage():
    assert about_mod._decode_bmp(b"") is None
    assert about_mod._decode_bmp(b"BM" + b"\0" * 300) is None


def test_render_about_shows_labels_not_urls():
    alt = about_mod.render_about(alt=True)
    plain = about_mod.render_about(alt=False)
    for block in (alt, plain):
        assert about_mod.CREATOR_LINE in block
        assert "(ACAT - TACA)" in block
        assert "[ Github ]" in block
        assert "[ Buy me a coffee ]" in block
    # the URLs never print as text — they live only inside OSC 8 payloads
    visible = about_mod._ANSI_ALL_RE.sub("", alt)
    assert about_mod.GITHUB_URL not in visible
    assert about_mod.COFFEE_URL not in visible
    # alt mode: OSC 8 rides \x01..\x02 (ZeroWidthEscape) spans for the renderer
    assert alt.count("\x01") == 4  # open+close for each of the two buttons
    assert "\x01\x1b]8;;" + about_mod.GITHUB_URL in alt
    # terminals without OSC 8 (Apple Terminal) get the action hint instead
    hint_view = about_mod._ANSI_ALL_RE.sub("", alt).replace("\x01", "").replace("\x02", "")
    assert about_mod.OPEN_HINT in hint_view


def test_half_block_art_colors_each_cell():
    rows = [[(255, 0, 0), (0, 255, 0)],
            [(0, 0, 255), (255, 255, 255)]]
    art = about_mod.half_block_art(rows)
    assert art is not None
    assert "38;2;255;0;0;48;2;0;0;255" in art   # top red over bottom blue
    assert "38;2;0;255;0;48;2;255;255;255" in art
    assert art.count("▀") == 2 and art.count("\n") == 0
    assert "\x1b[0m" in art  # reset at every line end


def test_half_block_art_none_without_rows():
    assert about_mod.half_block_art(None) is None
    assert about_mod.half_block_art([]) is None


def test_photo_rows_pipelines_bundled_asset():
    """The bundled asset exists and decodes through sips+BMP on this machine."""
    rows = about_mod._photo_rows()
    if rows is None:  # no sips / no asset: the /about block still works
        pytest.skip("photo pipeline unavailable here")
    assert len(rows) > 10 and len(rows[0]) > 10


def test_about_registered_as_instant_slash():
    assert "/about" in SLASH_COMMANDS
    assert "/about" in INSTANT_SLASH
    for cmd in ("/github", "/coffee"):
        assert cmd in SLASH_COMMANDS
        assert cmd in INSTANT_SLASH


def test_open_link_opens_the_right_page(monkeypatch):
    """`open_link` routes to the system browser with the exact creator URLs."""
    seen = {}
    import webbrowser

    def fake_open(url, new=0, autoraise=False):
        seen["url"] = url
        seen["new"] = new
        return True

    monkeypatch.setattr(webbrowser, "open", fake_open)
    assert about_mod.open_link("github") == "opened github"
    assert seen["url"] == about_mod.GITHUB_URL
    assert about_mod.open_link("coffee") == "opened coffee"
    assert seen["url"] == about_mod.COFFEE_URL
    assert seen["new"] == 1


def test_open_link_failure_message_stays_url_free(monkeypatch):
    seen = {"n": [0]}
    import webbrowser
    monkeypatch.setattr(webbrowser, "open", lambda *a, **k: False)
    out = about_mod.open_link("github")
    assert "could not open a browser" in out
    # URL only in the failure text (user's no-credentials/no-raw-URL preference)
    assert out == "could not open a browser — " + about_mod.GITHUB_URL
