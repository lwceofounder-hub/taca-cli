#!/usr/bin/env bash
#
# taca-cli installer: fetches the latest source from GitHub, installs it in an
# isolated venv and puts the `taca` command on your PATH.
#
#   bash install.sh              install (or reinstall over an existing one)
#   bash install.sh update       re-fetch the latest code from GitHub
#   bash install.sh uninstall    remove everything this script installed
#
# Custom locations (optional):
#   TACA_INSTALL_DIR=...  app directory     (default ~/.local/share/taca-cli)
#   TACA_BIN_DIR=...      symlink location  (default ~/.local/bin)
#   TACA_REF=...          branch or tag     (default main)

set -euo pipefail

REPO="lwceofounder-hub/taca-cli"
REF="${TACA_REF:-main}"
INSTALL_DIR="${TACA_INSTALL_DIR:-$HOME/.local/share/taca-cli}"
BIN_DIR="${TACA_BIN_DIR:-$HOME/.local/bin}"
RAW_URL="https://raw.githubusercontent.com/$REPO/$REF"

msg()  { printf '\033[1;36m==>\033[0m \033[1m%s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m ✔ \033[0m%s\n' "$*"; }
warn() { printf '\033[1;33m ! \033[0m%s\n' "$*" >&2; }
die()  { printf '\033[1;31m✘ %s\033[0m\n' "$*" >&2; exit 1; }

command_exists() { command -v "$1" >/dev/null 2>&1; }

# ---------- make the installed command reachable in NEW shells ----------
# macOS/Windows-fresh $HOME does NOT have ~/.local/bin on PATH; a warn-only
# message scrolls past and the user is left with "command not found" in
# every terminal (reported 2026-12-27). Wire it into the rc file instead —
# idempotent markered block, removed by uninstall.
path_wired_for_taca() {
  [ -f "$1" ] && grep -q '# >>> taca-cli >>>' "$1" && grep -q "$BIN_DIR" "$1"
}

ensure_path_wired() {
  local rc shell
  shell="$(basename "${SHELL:-/bin/zsh}")"
  case "$shell" in
    zsh)  rc="$HOME/.zshrc" ;;
    fish) rc="$HOME/.config/fish/config.fish" ;;
    bash) if [ -f "$HOME/.bash_profile" ]; then rc="$HOME/.bash_profile"; else rc="$HOME/.bashrc"; fi ;;
    *)    rc="$HOME/.profile" ;;
  esac
  if path_wired_for_taca "$rc"; then
    ok "PATH already wired for taca ($rc)"
    return 0
  fi
  if echo "$PATH" | tr ':' '\n' | grep -qx "$BIN_DIR"; then
    ok "PATH ready — taca is callable"
    return 0
  fi
  mkdir -p "$(dirname "$rc")"
  if [ "$shell" = "fish" ]; then
    {
      echo ""
      echo "# >>> taca-cli >>>"
      echo "fish_add_path -g \"$BIN_DIR\""
      echo "# <<< taca-cli <<<"
    } >> "$rc"
  else
    {
      echo ""
      echo "# >>> taca-cli >>>"
      echo "export PATH=\"$BIN_DIR:\$PATH\""
      echo "# <<< taca-cli <<<"
    } >> "$rc"
  fi
  ok "PATH wired into $rc"
  warn "Run  source $rc  (or open a NEW terminal) so 'taca' resolves in this one"
}

# ---------- pick a Python >= 3.9 (3.11+ preferred; runtime code is 3.9-compatible) ----------
pick_python() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 python3.10 python3.9 python3; do
    if command_exists "$candidate" && "$candidate" -c 'import sys; exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

# ---------- fetch latest source ----------
fetch_source() {
  local dest="$1"
  msg "Downloading taca-cli ($REF) from github.com/$REPO"
  if command_exists git; then
    git clone --depth 1 --branch "$REF" "https://github.com/$REPO.git" "$dest" 2>/dev/null \
      || die "git clone failed — check your internet connection and that '$REF' exists on github.com/$REPO"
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

install_taca() {
  msg "Installing taca-cli"
  local tmp
  tmp="$(mktemp -d)"
  # trap fires after $tmp's scope dies under set -u, so keep the path in a
  # global and clean it up with a default guard.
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

  # pip's requires-python metadata says 3.11+, but the runtime code is
  # 3.9-compatible — ignore the metadata gate so 3.9/3.10 machines can install.
  "$INSTALL_DIR/.venv/bin/pip" install --quiet --upgrade pip

  local pip_args=(--quiet --ignore-requires-python)
  # Python < 3.10: many transitive deps (typer/pydantic/prompt_toolkit/...) have
  # dropped 3.9 at runtime; constraints/py39.txt pins the last known-good matrix.
  if [ "$("$py" -c 'import sys; print(1 if (sys.version_info[0], sys.version_info[1]) < (3, 10) else 0)')" = "1" ]; then
    pip_args+=(--constraint "$INSTALL_DIR/constraints/py39.txt")
    ok "Python 3.9 detected — using proven dependency matrix (constraints/py39.txt)"
  fi
  "$INSTALL_DIR/.venv/bin/pip" install "${pip_args[@]}" "$INSTALL_DIR"
  ok "Package installed"

  mkdir -p "$BIN_DIR"
  ln -sf "$INSTALL_DIR/.venv/bin/taca" "$BIN_DIR/taca"
  ok "Symlinked $BIN_DIR/taca"

  ensure_path_wired

  if ! command_exists ollama; then
    warn "Ollama not found. taca needs an OpenAI-compatible server:"
    warn "    https://ollama.com  →  ollama pull muse-glimmer-1.5:30b-q4_K"
  else
    ok "Ollama detected — pull a model if you haven't: ollama pull muse-glimmer-1.5:30b-q4_K"
  fi

  # shellcheck disable=SC2318
  VERSION="$("$BIN_DIR/taca" --version 2>/dev/null || echo "unknown")"
  echo
  msg "Installed $VERSION"
  echo "    command:   $BIN_DIR/taca"
  echo "    directory: $INSTALL_DIR"
  if ! command_exists taca; then
    warn "This shell can't resolve 'taca' yet."
    warn "Open a new terminal, or run:  source  your shell's rc file"
    warn "Until then, the full path works:  $BIN_DIR/taca"
  fi
  echo
  echo "  Start:   cd your-project && taca"
  echo "  Try:     taca \"fix the failing build in tests/\""
  echo
}

uninstall_taca() {
  msg "Uninstalling taca-cli"
  [ -e "$INSTALL_DIR" ] && rm -rf "$INSTALL_DIR" && ok "Removed $INSTALL_DIR"
  [ -L "$BIN_DIR/taca" ] && rm -f "$BIN_DIR/taca" && ok "Removed $BIN_DIR/taca"
  # remove the markered PATH block the installer added
  for rc in "$HOME/.zshrc" "$HOME/.zprofile" "$HOME/.bashrc" \
            "$HOME/.bash_profile" "$HOME/.profile" \
            "$HOME/.config/fish/config.fish"; do
    if [ -f "$rc" ] && grep -q '# >>> taca-cli >>>' "$rc"; then
      awk 'BEGIN{skip=0} /# >>> taca-cli >>>/{skip=1; next}
           /# <<< taca-cli <<</{skip=0; next} skip==0{print}' "$rc" > "$rc.tmp" \
        && mv "$rc.tmp" "$rc" && ok "Removed PATH block from $rc"
    fi
  done
  [ -e "$HOME/.taca" ] && warn "Left your config & saved sessions in ~/.taca (delete manually if you want)"
  ok "Done"
}

case "${1:-install}" in
  install)   install_taca ;;
  update)    install_taca ;;
  uninstall) uninstall_taca ;;
  -h|--help)
    cat <<USAGE
taca-cli installer

  bash install.sh              install (skips re-download conflicts by replacing)
  bash install.sh update       same as install — re-fetches the latest code
  bash install.sh uninstall    remove the app directory and the taca symlink

Environment:
  TACA_INSTALL_DIR   app directory     (default ~/.local/share/taca-cli)
  TACA_BIN_DIR       symlink location  (default ~/.local/bin)
  TACA_REF           branch or tag     (default main)
USAGE
    ;;
  *) die "Unknown option: $1 (try --help)" ;;
esac
