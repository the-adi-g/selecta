# One-click selecta — design

**Status:** draft for approval · 2026-11-30

## Intent

The owner wants to share selecta with friends who have **no coding
experience**. Today a newcomer needs a terminal, Python + `uv`, a git clone,
a terminal wizard, and ~10 unguided steps on Spotify's developer dashboard.
The goal: **download a zip, double-click, follow the screens, get music.**
After the first setup, opening selecta and getting new music is one
double-click.

## Goals

1. **Double-click to start** on macOS and Windows. No terminal typing, no
   prior installs (no Python, no git, no Docker).
2. **A guided setup in the browser** that replaces `selecta init` for these
   users, with real hand-holding through creating a Spotify developer app
   (decided: each friend makes **their own** Spotify app, so no shared
   credentials and no single point of revocation).
3. **One-click runs afterwards:** opening the app shows the dashboard and
   starts fetching new music.
4. **Windows support** for the whole pipeline (it is macOS/Linux only today).
5. **Shareable without making the repo public:** the zip is self-contained.

## Non-goals

- Signed/notarised apps or an installer (`.pkg`, `.msi`). Revisit only if the
  unsigned-file warning proves to be a real blocker.
- Background scheduling for these users (launchd/Task Scheduler). selecta
  fetches when opened, and while left open (see "While open").
- Auto-update. Updating = download the new zip, double-click again.
- A Linux launcher. Linux users keep the README/CLI path.
- Changing the CLI, Docker path, or pipeline behaviour for existing users.

## Anti-goals (would be a failure even if it "works")

- Any step that requires typing into a terminal during normal use.
- Shipping, embedding, or sharing anyone's Spotify or Soulseek credentials.
- Bundling the sockseek binary in the zip (it stays fetched at runtime, as
  today: aggregation, AGPL-clean).
- Lowering the quality floor or skipping any CLAUDE.md golden rule to make
  setup "easier".
- Telemetry or phoning home.

## Constraints

- All CLAUDE.md rules hold: `APP_NAME`-derived names everywhere; tests
  offline with fakes; secrets only in `.env`/keyring; every new tool's
  license recorded in `LICENSES.md`; idempotent re-runs.
- The web server stays standard-library only (current design choice in
  `web/server.py`); setup endpoints use the existing token + origin checks.
- The Spotify redirect URI stays `http://127.0.0.1:48721/callback`
  (already in every existing app's settings).
- Spotify requires the developer-app owner to have **Premium**. Each friend
  therefore needs Premium; setup must say so on its first screen, not after
  ten steps.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A ✅** | **Zip with a double-click launcher** (`.command` / `.bat`) that bootstraps `uv`, installs the bundled wheel, and opens the browser UI | Small, uses the existing web UI, one codebase. One-time "unidentified developer" warning to walk users past. |
| B | Frozen app (PyInstaller/Briefcase `.app`/`.exe`) | Feels native, works offline at install. Same unsigned warning unless paying $99/yr for Apple signing; per-OS build pipeline; much more maintenance. |
| C | Docker (`setup.sh`) | Exists already; Docker Desktop is too much to ask of non-coders. |

**Picked A** (Claude's call; the owner handed over the how). It reuses the
browser UI and keeps one install path for everyone.

## Design

### 1. What a friend downloads

One zip per OS, built by CI on a version tag and attached to a GitHub
Release (and sendable directly, e.g. via Drive/AirDrop, while the repo is
private):

```
selecta-mac.zip                    selecta-windows.zip
└── selecta/                       └── selecta/
    ├── Start selecta.command          ├── Start selecta.bat
    ├── READ ME FIRST.txt              ├── READ ME FIRST.txt
    ├── LICENSE                        ├── LICENSE
    └── app/selecta-X.Y.Z-py3-none-any.whl  └── app/selecta-X.Y.Z-…whl
```

`READ ME FIRST.txt` is short: what this is, the use-responsibly note, the
two things you need (Spotify Premium, ~15 minutes once), and how to get past
the first-open warning (macOS: right-click → Open, or System Settings →
Privacy & Security → Open Anyway; Windows: "More info" → "Run anyway").
Fallback for a locked-down Mac: one line to paste into Terminal.

### 2. The launcher

Behaviour (same on both OSes; `.command` is bash, `.bat` calls a small
PowerShell block):

1. Find `uv` (PATH, then its default install location). If missing, install
   it with Astral's official installer, user-local, no admin rights.
2. If the installed selecta version differs from the bundled wheel,
   `uv tool install --force <wheel>` (uv fetches a managed Python as
   needed). Same version → skip. Idempotent.
3. Run `selecta app`. Leave the window open with a plain message:
   "selecta is running in your browser. Close this window to stop it."

Errors print one plain sentence plus "send a screenshot of this window to
whoever gave you selecta", and the window stays open (no flash-and-vanish).

### 3. `selecta app` (new CLI command)

`serve` + opinionated defaults for the launcher:

- Fixed port (8765); if already running, just open the browser to it
  instead of failing.
- Opens the browser with the token URL.
- **Not configured yet** → the browser lands on the setup flow.
  **Configured** → the dashboard, and a run starts automatically
  ("fetch on open", a setting, default on).
- **While open:** re-runs every few hours (a setting, default 6h), so leaving
  it open behaves like the scheduled CLI.

### 4. Setup flow (in the browser)

A new page in the web UI, one step per screen, progress dots, Back/Next.
Each step is saved as it completes, so closing mid-way resumes at the
same step.

1. **Welcome:** what selecta does, the use-responsibly note, "You'll need
   Spotify Premium and about 15 minutes, once."
2. **Music folder:** default `~/Music/selecta` (Windows:
   `%USERPROFILE%\Music\selecta`), editable, checked for writability.
   Other settings keep their defaults (FLAC preferred, MP3 ≥ 320).
3. **Soulseek:** "We'll make you a free Soulseek account." Generate a
   username (`<APP_NAME>-<random>`) and a strong password, save to `.env`.
   "I already have one" reveals two fields. (Soulseek registers a new
   name on first login.)
4. **Spotify app (the hand-holding):** a checklist, one action per line,
   each with a ✓ the user ticks:
   - "Open the Spotify developer dashboard" (button, new tab) → log in.
   - "Accept the developer terms if asked."
   - "Click **Create app**" and fill in the fields, each with a
     **Copy** button: app name, description, Redirect URI
     `http://127.0.0.1:48721/callback` (with a warning that it must match
     exactly), tick **Web API**, Save.
   - "Open **Settings**, copy the **Client ID** and paste it here; click
     *View client secret*, copy it and paste it here."
   - On paste: **verify immediately** (client-credentials token request) and
     say ✓ or exactly what's wrong ("That ID/secret pair doesn't work.
     Check you copied the whole secret").
   - "Under **User Management**, add the email of your Spotify account."
   - **Log in with Spotify** button → existing loopback auth flow → ✓.
   - A "Something went wrong?" panel maps the known Spotify errors (invalid
     redirect URI, user not registered, Premium required) to a fix each.
5. **First playlist:** paste a Spotify playlist link; it is read immediately
   and shows "47 tracks found". Optional "add another".
6. **Done:** "Get my music" → dashboard, first run starts.

All setup endpoints are token-protected writes like the existing ones. The
wizard's file-writing logic (`wizard.py`) is reused, not duplicated:
the browser flow and `selecta init` write identical config.

### 5. Dashboard polish for non-coders

Existing UI, plus: plain-language status ("312 songs ready · 4 still
looking"), a big **Get new music** button, **Open music folder** button,
and a **Settings** page to re-run any setup step (change folder, re-login to
Spotify, add/remove playlists).

### 6. Windows support

- `locking.py`: cross-platform lock (`msvcrt` on Windows, `fcntl` elsewhere).
- `config.py`: Windows config/data dirs under `%APPDATA%` / `%LOCALAPPDATA%`.
- `chmod` calls become best-effort on Windows.
- sockseek already has a `win-x64` mapping; verify extraction of `.exe`.
- CI runs the test suite on Linux, macOS, and Windows.

### 7. Release pipeline

GitHub Actions on tag `v*`: run the gate on all three OSes, build the
wheel, assemble both zips, attach them to the Release. README gains a short
"Not a coder? Download this" section at the top.

### 8. Licensing

`uv` (MIT/Apache-2.0) is fetched at runtime by the launcher, never bundled
or imported. Add it to `LICENSES.md`. The zip includes `LICENSE`; the wheel
contains the source, satisfying AGPL source availability.

## Decisions from review (Claude's calls; owner may override)

1. **Second double-click / session token.** The web token is persisted in the
   data dir (`0600`, like `.env`) and reused across launches, so a re-launch,
   a closed tab, or a bookmark keeps working. `selecta app` first probes
   `127.0.0.1:8765` for its own health endpoint: if it's selecta, just open the
   browser to the stored-token URL and exit; if the port is held by something
   else, say so in one plain sentence (no silent port fallback). The
   `new_token()` "never stored" docstring is updated to match. Threat model is
   unchanged in practice: anything that can read the data dir can already read
   `.env`.
2. **Changing the music folder after downloads.** Not supported in v1. Once
   the ledger holds any file, Settings shows the folder read-only with
   "Moving your library isn't supported yet." A safe "move library" feature
   is future work (FUTURE.md).
3. **Soulseek login check.** Setup verifies the Soulseek login if sockseek
   v3.0.5 offers a login-only/cheap way to do so (builder to confirm);
   otherwise setup skips it. Either way, the dashboard detects a login failure
   in sockseek's output and shows "Soulseek didn't accept your username or
   password" with a link back to that setup step. Generated usernames carry
   enough randomness that collisions are negligible.
4. **Pinned dependencies.** The zip ships a constraints file exported from
   `uv.lock` (`app/constraints.txt`), and the launcher installs with it, so
   every friend gets the tested versions. Platform wheels are not bundled
   (network is required at first launch anyway).
5. **CI cost on a private repo.** Lint + types + tests on Linux on every
   push/PR (cheap). macOS + Windows runs only on `v*` tags and manual
   dispatch, where the release is built.

## Left to the builder

- Exact visual design of the setup pages (match the existing `index.html`).
- How "configured?" is detected (presence/validity of settings + secrets).
- Whether `selecta app` shares code with `serve` via a helper or a flag.
- The PowerShell vs. pure-batch split in the Windows launcher.
- Error-message wording, within "one plain sentence + what to do".
