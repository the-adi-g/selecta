#!/usr/bin/env bash
# selecta — one-command setup (Docker path).
#
# Walks you through everything: checks Docker, prompts for your Soulseek (and
# optional Spotify) credentials, writes the config, builds the container image
# (with your approval — it's large), and does a first run.
#
# Safe to re-run: it shows you what already exists and asks before overwriting.
# Secrets are written only to docker/.env (chmod 0600) — never committed, never
# passed on a command line.
#
# Usage:  ./setup.sh
set -euo pipefail

# --------------------------------------------------------------------------- #
# Locate ourselves and the docker/ working dir (compose lives there).
# --------------------------------------------------------------------------- #
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_DIR="$REPO_ROOT/docker"
ENV_FILE="$DOCKER_DIR/.env"
CONFIG_DIR="$DOCKER_DIR/config"
DATA_DIR="$DOCKER_DIR/data"
SETTINGS_FILE="$CONFIG_DIR/settings.yaml"
WATCHLIST_FILE="$CONFIG_DIR/watchlist.yaml"

# --------------------------------------------------------------------------- #
# Pretty output + prompt helpers.
# --------------------------------------------------------------------------- #
if [ -t 1 ]; then
  BOLD=$'\033[1m'; DIM=$'\033[2m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'
  CYAN=$'\033[36m'; RED=$'\033[31m'; RESET=$'\033[0m'
else
  BOLD=""; DIM=""; GREEN=""; YELLOW=""; CYAN=""; RED=""; RESET=""
fi

say()   { printf '%s\n' "$*"; }
step()  { printf '\n%s==>%s %s%s%s\n' "$CYAN" "$RESET" "$BOLD" "$*" "$RESET"; }
info()  { printf '%s    %s%s\n' "$DIM" "$*" "$RESET"; }
ok()    { printf '%s ✓  %s%s\n' "$GREEN" "$*" "$RESET"; }
warn()  { printf '%s !  %s%s\n' "$YELLOW" "$*" "$RESET"; }
die()   { printf '%s ✗  %s%s\n' "$RED" "$*" "$RESET" >&2; exit 1; }

# ask "Prompt" "default" -> echoes the answer (default if blank).
ask() {
  local prompt="$1" default="${2:-}" reply
  if [ -n "$default" ]; then
    read -r -p "    $prompt [$default]: " reply || true
    printf '%s' "${reply:-$default}"
  else
    read -r -p "    $prompt: " reply || true
    printf '%s' "$reply"
  fi
}

# ask_secret "Prompt" -> echoes the secret without echoing keystrokes.
ask_secret() {
  local prompt="$1" reply
  read -r -s -p "    $prompt: " reply || true
  printf '\n' >&2
  printf '%s' "$reply"
}

# confirm "Prompt" -> returns 0 for yes, 1 for no (default No).
confirm() {
  local prompt="$1" reply
  read -r -p "    $prompt [y/N]: " reply || true
  case "$reply" in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

# --------------------------------------------------------------------------- #
# Banner
# --------------------------------------------------------------------------- #
cat <<BANNER

${BOLD}selecta — guided setup${RESET}
${DIM}Spotify/queries → Soulseek → analyzed, tagged, rekordbox-ready library.${RESET}

This will: check Docker, collect your credentials, write the config, build the
container image (with your OK), and do a first run. Nothing destructive happens
without a prompt.
BANNER

# --------------------------------------------------------------------------- #
# 1. Docker preflight
# --------------------------------------------------------------------------- #
step "1/6  Checking Docker"
if ! command -v docker >/dev/null 2>&1; then
  die "Docker is not installed. Install Docker Desktop (macOS/Windows) or Docker
    Engine (Linux) from https://docs.docker.com/get-docker/ and re-run ./setup.sh"
fi
if ! docker info >/dev/null 2>&1; then
  die "Docker is installed but not running. Start Docker Desktop (or the docker
    daemon) and re-run ./setup.sh"
fi
# Compose v2 (`docker compose`) preferred; fall back to legacy `docker-compose`.
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  die "Docker Compose not found. Update Docker Desktop, or install the compose plugin."
fi
ok "Docker is ready ($(docker --version | cut -d, -f1))."

ARCH="$(uname -m)"
if [ "$ARCH" = "arm64" ] || [ "$ARCH" = "aarch64" ]; then
  info "Apple Silicon / ARM detected — the image runs as linux/amd64 under"
  info "emulation (Essentia has no Linux-ARM build). Analysis is slower but works."
fi

# --------------------------------------------------------------------------- #
# 2. Credentials -> docker/.env (0600)
# --------------------------------------------------------------------------- #
step "2/6  Credentials"
info "Stored only in $ENV_FILE (chmod 0600). Never committed, never on a CLI flag."

WRITE_ENV=1
if [ -f "$ENV_FILE" ] && grep -q '[^[:space:]=]' "$ENV_FILE" 2>/dev/null; then
  warn "$ENV_FILE already exists."
  confirm "Overwrite it with new answers?" || WRITE_ENV=0
fi

if [ "$WRITE_ENV" = "1" ]; then
  say ""
  info "Soulseek is required for downloads. A dedicated account is recommended."
  SLSK_USER="$(ask "Soulseek username")"
  SLSK_PASS="$(ask_secret "Soulseek password")"
  [ -n "$SLSK_USER" ] && [ -n "$SLSK_PASS" ] || warn "Blank Soulseek creds — downloads will fail until you fill them in."

  say ""
  info "Spotify is optional — only used to READ playlist track lists (no audio)."
  info "Create an app at https://developer.spotify.com/dashboard for these."
  SPOTIFY_ID=""; SPOTIFY_SECRET=""
  if confirm "Set up Spotify playlist reading now?"; then
    SPOTIFY_ID="$(ask "Spotify Client ID")"
    SPOTIFY_SECRET="$(ask_secret "Spotify Client Secret")"
  fi

  say ""
  info "Telegram is optional (on-the-go ingestion, v0.2). Leave blank to skip."
  TELEGRAM_TOKEN=""; TELEGRAM_CHATS=""
  if confirm "Set up the Telegram bot now?"; then
    TELEGRAM_TOKEN="$(ask "Telegram bot token")"
    TELEGRAM_CHATS="$(ask "Allowed chat IDs (comma-separated)")"
  fi

  mkdir -p "$DOCKER_DIR"
  umask 077
  cat > "$ENV_FILE" <<EOF
# selecta secrets — generated by setup.sh. Never commit. Never pass as CLI flags.
SLSK_USER=$SLSK_USER
SLSK_PASS=$SLSK_PASS
SPOTIFY_CLIENT_ID=$SPOTIFY_ID
SPOTIFY_CLIENT_SECRET=$SPOTIFY_SECRET
TELEGRAM_BOT_TOKEN=$TELEGRAM_TOKEN
TELEGRAM_ALLOWED_CHAT_IDS=$TELEGRAM_CHATS
EOF
  chmod 600 "$ENV_FILE"
  ok "Wrote $ENV_FILE (0600)."
else
  info "Keeping the existing $ENV_FILE."
fi

# --------------------------------------------------------------------------- #
# 3. Settings -> docker/config/settings.yaml
# --------------------------------------------------------------------------- #
step "3/6  Library & analysis settings"

WRITE_SETTINGS=1
if [ -f "$SETTINGS_FILE" ]; then
  warn "$SETTINGS_FILE already exists."
  confirm "Overwrite it with new answers?" || WRITE_SETTINGS=0
fi

if [ "$WRITE_SETTINGS" = "1" ]; then
  NAME_FORMAT="$(ask "Filename layout (tokens: {artist} {title} {album})" "{artist} - {title}")"
  PREF_FORMAT="$(ask "Preferred format (flac/mp3)" "flac")"
  KEY_BACKEND="$(ask "Key backend (keyfinder = best, bundled; essentia = no extra dep)" "keyfinder")"
  # WAV can't hold tags, so transcoding is on by default; only "no" turns it off.
  TRANSCODE="true"
  if ! confirm "Transcode WAV → FLAC on import? (recommended — WAV can't hold tags)"; then
    TRANSCODE="false"
  fi

  mkdir -p "$CONFIG_DIR"
  cat > "$SETTINGS_FILE" <<EOF
# selecta settings — generated by setup.sh; edit any time.
# Precedence: SELECTA_* env vars > this file > built-in defaults. Secrets: .env.

library:
  # Inside the container the library lives at /data/library, which is
  # $DATA_DIR/library on this host. Point rekordbox there.
  path: /data/library
  name_format: "$NAME_FORMAT"
  transcode_wav_to_flac: $TRANSCODE

sync:
  preferred_format: $PREF_FORMAT
  # Pass any extra sldl flag straight through, e.g. ["--fast-search"].
  extra_args: []

analysis:
  bpm: true
  key: true
  energy: true
  genre: true
  mood: true
  key_backend: $KEY_BACKEND     # keyfinder | essentia

schedule:
  mode: manual                  # this script does one-shot runs
EOF
  ok "Wrote $SETTINGS_FILE."
else
  info "Keeping the existing $SETTINGS_FILE."
fi

# --------------------------------------------------------------------------- #
# 4. Watchlist -> docker/config/watchlist.yaml
# --------------------------------------------------------------------------- #
step "4/6  What to fetch"

mkdir -p "$CONFIG_DIR"
if [ ! -f "$WATCHLIST_FILE" ]; then
  printf '# Sources selecta fetches each run. Add more with `selecta add`.\nentries: []\n' > "$WATCHLIST_FILE"
fi

if confirm "Add a Spotify playlist URL or an 'artist - title' query now?"; then
  SOURCE="$(ask "Playlist URL or query")"
  if [ -n "$SOURCE" ]; then
    CRATE="$(ask "Crate/grouping name (optional)" "")"
    {
      # If the file is still the empty stub, replace it; otherwise append.
      if grep -qE '^entries:\s*\[\]\s*$' "$WATCHLIST_FILE"; then
        printf '# Sources selecta fetches each run. Add more with `selecta add`.\nentries:\n' > "$WATCHLIST_FILE"
      fi
      printf '  - source: "%s"\n' "$SOURCE" >> "$WATCHLIST_FILE"
      [ -n "$CRATE" ] && printf '    crate: "%s"\n' "$CRATE" >> "$WATCHLIST_FILE"
    }
    ok "Added to watchlist: $SOURCE"
  fi
else
  info "No source added yet — you can run: $BOLD${COMPOSE[*]} run --rm selecta add \"<url|query>\"$RESET"
fi

# --------------------------------------------------------------------------- #
# 5. Build the image (large — ask first)
# --------------------------------------------------------------------------- #
step "5/6  Build the container image"
info "This bundles Python, Essentia+TensorFlow, ffmpeg, and keyfinder-cli."
info "First build is a multi-GB download and can take several minutes."

if confirm "Build the image now?"; then
  ( cd "$DOCKER_DIR" && "${COMPOSE[@]}" build )
  ok "Image built."
  # Validate the config we just wrote by running doctor inside the container.
  info "Validating configuration…"
  if ( cd "$DOCKER_DIR" && "${COMPOSE[@]}" run --rm selecta doctor ); then
    ok "Configuration is valid."
  else
    warn "doctor reported issues above — review, then re-run when ready."
  fi
else
  warn "Skipped the build. Re-run ./setup.sh (or ${COMPOSE[*]} build in docker/) when ready."
  BUILT=0
fi

# --------------------------------------------------------------------------- #
# 6. First run (ask first)
# --------------------------------------------------------------------------- #
step "6/6  First run"
if [ "${BUILT:-1}" = "1" ] && confirm "Do a first run now? (sync → dedup → analyze → tag)"; then
  ( cd "$DOCKER_DIR" && "${COMPOSE[@]}" run --rm selecta run )
  ok "Run complete."
else
  info "When ready:  cd docker && ${COMPOSE[*]} run --rm selecta run"
fi

# --------------------------------------------------------------------------- #
# Done
# --------------------------------------------------------------------------- #
cat <<DONE

${GREEN}${BOLD}Setup complete.${RESET}

  Library (host):  ${BOLD}$DATA_DIR/library${RESET}
  Config:          $CONFIG_DIR/{settings,watchlist}.yaml
  Secrets:         $ENV_FILE (0600)

  Everyday commands (from the ${BOLD}docker/${RESET} directory):
    ${COMPOSE[*]} run --rm selecta status                 # what's in the library
    ${COMPOSE[*]} run --rm selecta add "<url|query>"      # queue more music
    ${COMPOSE[*]} run --rm selecta run                    # fetch → analyze → tag

  Next: import ${BOLD}$DATA_DIR/library${RESET} into rekordbox and "Reload Tags"
  (disable rekordbox's own key analysis first — see docs/rekordbox.md).
DONE
