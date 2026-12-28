"""Installer parity tripwire (user rule, 2026-12-28): "whenever the
taca-cli (for mac) is updated, it gets updated in the ps file, too."

install.sh (macOS/Linux) and taca-cli.ps1 (Windows) are twins that must
expose the same surface. When a step lands in one, the other has to be
updated in the same commit — this test fails until it is. Markers are
deliberately cheap string probes, not parsers: they catch the realistic
failure (one twin gains a step and the other is forgotten).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASH = (ROOT / "install.sh").read_text()
PS1 = (ROOT / "taca-cli.ps1").read_text()

# (label, install.sh marker regex, taca-cli.ps1 marker regex)
PARITY_MARKERS = [
    ("repo url",
     r"REPO='lwceofounder-hub/taca-cli'",
     r"Repo = 'lwceofounder-hub/taca-cli'"),
    ("modes install/update/uninstall",
     r"install\)\s+install_taca|update\)\s+install_taca|uninstall\)\s+uninstall_taca",
     r"'install'\s+\{ Install-Taca \}|'update'\s+\{ Install-Taca \}|'uninstall'\s+\{ Uninstall-Taca \}"),
    ("py39 requirement probe",
     r"sys\.version_info >= \(3, 9\)",
     r"sys\.version_info >= \(3, 9\)"),
    ("requires-python metadata bypass",
     r"--ignore-requires-python",
     r"--ignore-requires-python"),
    ("py39 constraint matrix",
     r"constraints/py39\.txt",
     r"constraints/py39\.txt"),
    ("markered PATH block",
     r"# >>> taca-cli >>>",
     r"# >>> taca-cli >>>"),
    ("ollama model guidance",
     r"muse-glimmer-1\.5:30b-q4_K",
     r"muse-glimmer-1\.5:30b-q4_K"),
    ("one-liner fetch from GitHub",
     r"curl -fsSL .*install\.sh \| bash",
     r"irm .*taca-cli\.ps1 \| iex"),
    ("TACA-says comment convention",
     r"TACA says:",
     r"TACA says:"),
]


def test_installer_parity_markers():
    missing = []
    for label, bash_re, ps_re in PARITY_MARKERS:
        if not re.search(bash_re, BASH):
            missing.append("install.sh lost/misnamed: %s" % label)
        if not re.search(ps_re, PS1):
            missing.append("taca-cli.ps1 lost/misnamed: %s" % label)
    assert not missing, (
        "install.sh and taca-cli.ps1 drifted apart (user rule: every installer "
        "update lands in BOTH twins in the same commit) -> " + "; ".join(missing))


def test_both_update_modes_clear_stale_installs():
    """`update` must not be a pip no-op: a surviving old venv makes pip skip
    the new code ('already satisfied'). install.sh rm -rf's the install dir;
    taca-cli.ps1 must clear it too (2026-12-28 Windows-update fix)."""
    assert re.search(r'rm -rf "\$INSTALL_DIR"', BASH)
    assert "Cleared the previous install" in PS1
    assert "Remove-Item -Recurse -Force $InstallDir" in PS1
