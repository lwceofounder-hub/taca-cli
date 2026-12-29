#!/usr/bin/env bash
# TACA says: taca-cli installer for macOS / Linux - the bash twin of taca-cli.ps1.
# TACA says: It fetches the latest source from GitHub, installs it in an isolated
# TACA says: venv and puts the `taca` command on your PATH.
# TACA says:   ./install.sh              install (or reinstall over an existing one)
# TACA says:   ./install.sh update       re-fetch the latest code from GitHub
# TACA says:   ./install.sh uninstall    remove everything this script installed
# TACA says: Or run it straight from the web without saving a file first:
# TACA says:   curl -fsSL https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/install.sh | bash
# TACA says: Custom locations (optional):
# TACA says:   TACA_INSTALL_DIR=...  app directory     (default ~/.local/share/taca-cli)
# TACA says:   TACA_BIN_DIR=...      symlink location  (default ~/.local/bin)
# TACA says:   TACA_REF=...          branch or tag     (default main)

set -euo pipefail

REPO='lwceofounder-hub/taca-cli'
REF="${TACA_REF:-main}"
INSTALL_DIR="${TACA_INSTALL_DIR:-$HOME/.local/share/taca-cli}"
BIN_DIR="${TACA_BIN_DIR:-$HOME/.local/bin}"

msg() {
    # TACA says: section header (the cyan "==>" of the installer output)
    printf '==> %s\n' "$1"
}

ok() {
    # TACA says: success line (green check)
    printf '[+] %s\n' "$1"
}

warn() {
    # TACA says: warning line (yellow "!")
    printf '[!] %s\n' "$1"
}

die() {
    # TACA says: fatal error - message on stderr, exit code 1
    printf '[X] %s\n' "$1" >&2
    exit 1
}

command_exists() {
    # TACA says: command -v twin of the PowerShell Test-Cmd probe
    command -v "$1" >/dev/null 2>&1
}

pick_python() {
    # TACA says: pick a Python >= 3.9 (3.11+ preferred; runtime code is
    # TACA says: 3.9-compatible), mirroring taca-cli.ps1's Pick-Python.
    # TACA says: First candidate that runs and passes the version probe wins.
    local c
    for c in python3 python python3.13 python3.12 python3.11 python3.10 python3.9; do
        command_exists "$c" || continue
        if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
            command -v "$c"
            return 0
        fi
    done
    return 1
}

fetch_source() {
    # TACA says: fetch latest source - git clone (shallow) when git exists,
    # TACA says: otherwise the codeload tarball (needs curl or wget)
    local dest="$1"
    msg "Downloading taca-cli ($REF) from github.com/$REPO"
    if command_exists git; then
        git clone --depth 1 --branch "$REF" "https://github.com/$REPO.git" "$dest" 2>/dev/null \
            || die "git clone failed - check your internet connection and that '$REF' exists on github.com/$REPO"
        # TACA says: the installed app dir must NOT be a git repository - the
        # runtime's /uninstall refuses to delete anything holding .git (it
        # guards dev checkouts), so a repo-in-app-dir would break /uninstall
        # for every curl|bash install. Drop it; update re-fetches fresh.
        rm -rf "$dest/.git"
    else
        command_exists curl || command_exists wget || die "Need git, curl or wget to download taca-cli"
        local tarball="https://github.com/$REPO/archive/refs/heads/$REF.tar.gz"
        if command_exists curl; then
            curl -fsSL "$tarball" -o "$dest.tar.gz" || die "Download failed (curl)"
        else
            wget -qO "$dest.tar.gz" "$tarball" || die "Download failed (wget)"
        fi
        mkdir -p "$dest"
        tar -xzf "$dest.tar.gz" -C "$dest" --strip-components 1
        rm -f "$dest.tar.gz"
    fi
    ok "Source ready"
}

PROFILE_MARKER='# >>> taca-cli >>>'

path_wired() {
    # TACA says: is the markered PATH block already present AND pointing at $BIN_DIR?
    [ -f "$1" ] \
        && grep -qF "$PROFILE_MARKER" "$1" 2>/dev/null \
        && grep -qF "$BIN_DIR" "$1" 2>/dev/null
}

ensure_path_wired() {
    # TACA says: PATH wiring - markered, idempotent block appended to every rc
    # TACA says: file that already exists (created only if none do), removed
    # TACA says: again by uninstall.
    local wired=0 rc touched=0
    for rc in "$HOME/.profile" "$HOME/.bashrc" "$HOME/.zshrc"; do
        if path_wired "$rc"; then
            ok "PATH already wired for taca ($rc)"
            wired=1
            continue
        fi
        if [ -f "$rc" ]; then
            {
                printf '\n%s\n' "$PROFILE_MARKER"
                printf 'case ":$PATH:" in *":%s:"*) ;; *) export PATH="%s:$PATH" ;; esac\n' "$BIN_DIR" "$BIN_DIR"
                printf '%s\n' '# <<< taca-cli <<<'
            } >> "$rc"
            ok "PATH wired into $rc"
            wired=1
            touched=1
        fi
    done
    if [ "$wired" -eq 0 ]; then
        # TACA says: no rc file existed at all - create the POSIX login profile
        {
            printf '%s\n' "$PROFILE_MARKER"
            printf 'case ":$PATH:" in *":%s:"*) ;; *) export PATH="%s:$PATH" ;; esac\n' "$BIN_DIR" "$BIN_DIR"
            printf '%s\n' '# <<< taca-cli <<<'
        } >> "$HOME/.profile"
        ok "PATH wired into $HOME/.profile (created)"
    fi
    if [ "$touched" -eq 1 ]; then
        warn 'Open a NEW terminal (or re-source your rc file) so PATH picks taca up'
    fi
}

strip_path_block() {
    # TACA says: strip the markered block from every rc file that has it
    local rc tmp
    for rc in "$HOME/.profile" "$HOME/.bashrc" "$HOME/.zshrc"; do
        [ -f "$rc" ] || continue
        grep -qF "$PROFILE_MARKER" "$rc" 2>/dev/null || continue
        tmp="$(mktemp)"
        awk 'BEGIN{skip=0} /^# >>> taca-cli >>>$/{skip=1; next} /^# <<< taca-cli <<<$/{skip=0; next} skip==0{print}' "$rc" > "$tmp"
        if [ ! -s "$tmp" ]; then
            # TACA says: we created this rc file - remove it with the block
            rm -f "$rc" "$tmp"
            ok "Removed $rc (created by taca)"
        else
            mv "$tmp" "$rc"
            ok "Removed PATH block from $rc"
        fi
    done
}

install_taca() {
    msg "Installing taca-cli"
    local tmp
    tmp="$(mktemp -d)"
    # TACA says: the EXIT trap fires after $tmp's scope dies under set -u, so
    # TACA says: keep the path in a global and clean it up with a default guard.
    TACA_TMP="$tmp"
    trap 'rm -rf "${TACA_TMP:-}" 2>/dev/null' EXIT

    fetch_source "$tmp/taca-cli"

    local py
    py="$(pick_python)" || die "Python 3.9+ not found. Install it first (https://www.python.org/downloads/) and re-run."

    msg "Building virtualenv with $py"
    rm -rf "$INSTALL_DIR"
    mkdir -p "$(dirname "$INSTALL_DIR")"
    mv "$tmp/taca-cli" "$INSTALL_DIR"
    "$py" -m venv "$INSTALL_DIR/.venv"

    # TACA says: pip's requires-python metadata says 3.11+, but the runtime code
    # TACA says: is 3.9-compatible - ignore the metadata gate so 3.9/3.10 machines can install.
    "$INSTALL_DIR/.venv/bin/pip" install --quiet --upgrade pip

    local pip_args=(--quiet --ignore-requires-python)
    # TACA says: Python < 3.10: many transitive deps (typer/pydantic/prompt_toolkit/...)
    # TACA says: have dropped 3.9 at runtime; constraints/py39.txt pins the last
    # TACA says: known-good matrix.
    if [ "$("$py" -c 'import sys; print(1 if (sys.version_info[0], sys.version_info[1]) < (3, 10) else 0)')" = "1" ]; then
        pip_args+=(--constraint "$INSTALL_DIR/constraints/py39.txt")
        ok "Python 3.9 detected - using proven dependency matrix (constraints/py39.txt)"
    fi
    "$INSTALL_DIR/.venv/bin/pip" install "${pip_args[@]}" "$INSTALL_DIR"
    ok "Package installed"

    mkdir -p "$BIN_DIR"
    ln -sf "$INSTALL_DIR/.venv/bin/taca" "$BIN_DIR/taca"
    ok "Symlinked $BIN_DIR/taca"

    ensure_path_wired

    if ! command_exists ollama; then
        warn 'Ollama not found. taca needs an OpenAI-compatible server:'
        warn '    https://ollama.com  ->  ollama pull muse-glimmer-1.5:30b-q4_K'
    else
        ok "Ollama detected - pull a model if you haven't: ollama pull muse-glimmer-1.5:30b-q4_K"
    fi

    # TACA says: report the real installed version through the symlink
    local version='unknown'
    if version_out="$("$BIN_DIR/taca" --version 2>/dev/null)"; then
        version="$(printf '%s\n' "$version_out" | head -n 1)"
    fi
    printf '\n'
    msg "Installed $version"
    printf '    command:   %s\n' "$BIN_DIR/taca"
    printf '    directory: %s\n' "$INSTALL_DIR"
    if ! command_exists taca; then
        warn "This shell can't resolve 'taca' yet."
        warn 'Open a NEW terminal (the rc file is wired), or run:'
        warn "export PATH=\"$BIN_DIR:\$PATH\"   <- paste to use taca right now"
        warn "Until then, the full path works:  \"$BIN_DIR/taca\""
    fi
    printf '\n'
    printf '  Start:   cd your-project; taca\n'
    printf '  Try:     taca "fix the failing build in tests/"\n'
    printf '\n'
}

uninstall_taca() {
    # TACA says: remove app dir, symlink and rc wiring; ~/.taca (config, saved
    # TACA says: sessions, launch logs) is intentionally kept.
    msg 'Uninstalling taca-cli'
    if [ -e "$INSTALL_DIR" ]; then
        rm -rf "$INSTALL_DIR"
        ok "Removed $INSTALL_DIR"
    fi
    if [ -L "$BIN_DIR/taca" ] || [ -e "$BIN_DIR/taca" ]; then
        rm -f "$BIN_DIR/taca"
        ok "Removed $BIN_DIR/taca"
    fi
    strip_path_block
    if [ -d "$HOME/.taca" ]; then
        warn 'Left your config & saved sessions in ~/.taca (delete manually if you want)'
    fi
    ok 'Done'
}

show_help() {
    # TACA says: the usage text - Windows twin lives in taca-cli.ps1's Show-Help
    cat <<'HELP'
taca-cli installer (macOS / Linux)

  ./install.sh              install (replaces any previous install)
  ./install.sh update       same as install - re-fetches the latest code
  ./install.sh uninstall    remove the app directory, symlink and PATH wiring
  ./install.sh --help       this help

  One-liner without saving the file:
    curl -fsSL https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/install.sh | bash

Environment:
  TACA_INSTALL_DIR   app directory     (default ~/.local/share/taca-cli)
  TACA_BIN_DIR       symlink location  (default ~/.local/bin)
  TACA_REF           branch or tag     (default main)
HELP
}

main() {
    # TACA says: dispatcher - default mode is install, update re-runs it
    case "${1:-install}" in
        install)   install_taca ;;
        update)    install_taca ;;
        uninstall) uninstall_taca ;;
        help|-h|--help) show_help ;;
        *) warn "Unknown option: $1 (try --help)"; show_help; exit 1 ;;
    esac
}

main "$@"
