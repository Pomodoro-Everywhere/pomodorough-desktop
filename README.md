# Pomodorough for Linux, macOS, and Windows

<p align="center">
  <img src="src/pomodorough/resources/icon.svg" alt="Pomodorough" width="96">
</p>

<p align="center">
  Desktop, command-line, and terminal clients for the local-first Pomodorough timer.
</p>

<p align="center">
  <a href="https://pomodorough.egigoka.me">Web app</a> |
  <a href="https://pomodorough.egigoka.me/privacy">Privacy policy</a> |
  <a href="https://github.com/Pomodoro-Everywhere/pomodorough-server">Server</a> |
  <a href="https://pomodorough.egigoka.me/openapi.yaml">API specification</a>
</p>

<p align="center">
  <img src="screenshots/screenshot.png" alt="Pomodorough timer showing a paused focus session">
</p>

Pomodorough combines a native Qt desktop interface with scriptable
CLI and keyboard-driven TUI clients. All three share one SQLite database. Timer
actions, tasks, and duration changes are committed locally before they appear
on screen, then reconciled with the Pomodorough service when signed in.

## Highlights

- Native PySide6 desktop interface for Linux, macOS, and Windows
- Standalone Windows executable with no Python installation required
- CLI with human-readable and JSON output for scripts and status integrations
- Lightweight TUI for keyboard-first timer control
- Durable SQLite command, task, and duration queues
- Fully functional offline mode without an account
- Google OAuth with PKCE and a temporary loopback callback
- Secret Service token storage on Linux, including Secret Service-enabled KWallet
- Server-Sent Event revision stream for low-latency cross-device updates
- Deterministic hybrid logical clock merge and optimistic local replay
- User-local Linux installation compatible with SteamOS's immutable root

## Using the desktop app

- In **Tasks**, choose **Start focus** to begin now or **Use next** to queue a
  task. During a focus session, choose whether to switch the current session
  or change only the next one. **Complete** marks a task done. Right-click a
  task to pin it, set a session estimate or rename it.
- **Sessions** shows today's completed focus time. Open **Day and week** to
  see the past seven days and switch between active hours and the full day.
- In **Timer settings**, save focus and break lengths as a preset. Presets
  stay on this device. Applying one syncs the new durations when connected
  and leaves any running timer unchanged.
- Open **Device settings** to choose an Alpine or Dusk dial and enable
  locally generated rain during focus. Rain stops when focus pauses or ends.
- The four dots on the dial show progress toward a long break. A short
  five-note melody plays when a timer ends and completion sound is enabled.

## Requirements

- Python 3.11 or newer
- Windows 10 or newer, or a Linux desktop session, for the Qt application
- Linux account and Iroh features require `secret-tool` and a running, unlocked
  Secret Service provider on the desktop session D-Bus
- Optional [`uv`](https://docs.astral.sh/uv/) for faster installation

PySide6 is installed as a Python dependency.

## Run from source

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/pomodorough
```

On Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -e .
.venv\Scripts\pomodorough.exe
```

The desktop application can run entirely offline. Google sign-in enables
cross-device synchronization with the production service.

## Completion alert guarantee

Pomodorough sounds a completion alert while its process is running, including
when the window is hidden in the system tray. After sleep, it detects an overdue
owned timer and completes it when the process resumes.

Pomodorough does **not** install an operating-system alarm. If the process is
quit, killed, or unavailable during a reboot, no background completion alert is
guaranteed. The running timer remains durable: on the next launch, the owning
client deterministically completes an overdue timer and presents its alert.
Observer devices never finish a timer owned by another centralized-sync device.

## Install

### Windows

Download `Pomodorough-<version>-windows-x86_64.exe` and `SHA256SUMS.txt`
from the [latest GitHub release](https://github.com/Pomodoro-Everywhere/pomodorough-desktop/releases/latest).
The executable includes Python, Qt, and all application dependencies, so it can
run directly without installation.

Windows builds are currently unsigned and may trigger a Microsoft Defender
SmartScreen warning. Verify the downloaded executable against its published
SHA-256 checksum before running it.

### macOS

Install with [Homebrew](#homebrew), or build the app bundle from a source
checkout:

```sh
./install-this-mac.sh
```

The script builds `Pomodorough Desktop.app` with PyInstaller and installs it in
`/Applications`. Set `INSTALL_DIR` to install it somewhere else.

### Linux distributions

Install Python and its virtual environment support with your distribution's
package manager. For example:

```sh
# Debian or Ubuntu
sudo apt install python3 python3-venv curl libsecret-tools gnome-keyring

# Fedora
sudo dnf install python3 curl libsecret gnome-keyring

# Arch Linux
sudo pacman -S python curl libsecret gnome-keyring
```

Download the release source and install the desktop entry, icon, virtual
environment, and all three executables below `~/.local`:

```sh
curl -LO https://github.com/Pomodoro-Everywhere/pomodorough-desktop/releases/download/v0.63.0/pomodorough_linux-0.63.0.tar.gz
tar -xzf pomodorough_linux-0.63.0.tar.gz
cd pomodorough_linux-0.63.0
./deploy/install.sh
```

No system files are modified.

### Linux secure storage

The Python wheel, source installation, and user-local installer cannot install
system packages. Install the prerequisites above before using Google sign-in or
Iroh. GNOME Keyring supplies `org.freedesktop.secrets`; KWallet works only when
its Secret Service interface is enabled. Start and unlock the provider through
your desktop session. Run Pomodorough as that desktop user, not through `sudo`.

Check availability without writing credentials:

```sh
python3 -c 'from pomodorough.secure_store import PlatformSecretStore; ready, reason = PlatformSecretStore().availability(); print(reason); raise SystemExit(0 if ready else 1)'
```

Use the Python executable from the installed virtual environment when needed,
such as `~/.local/share/pomodorough/venv/bin/python`. A successful check proves
service access, not permission to save into a locked keyring. If storage is
unavailable or locked, the application reports the failure and the steps to
retry. It does not switch new credentials to plaintext files. Timer, task, CLI,
and TUI operations remain available offline.

Existing mode-0600 `session.json` credentials remain readable, including when
Secret Service is unavailable. A signed-out tombstone remains authoritative.
Keep the file private and do not delete it to work around a provider error.
The next successful credential save uses Secret Service and removes the legacy
file. The legacy file backend remains available to callers that explicitly
construct `TokenStore(device_id, secret_store=None)`; normal application wiring does not
select it automatically.

### SteamOS

SteamOS users with a Nix-managed shell can force the system Python while still
making `uv` available:

```sh
PATH="$HOME/.nix-profile/bin:$PATH" \
  env -u LOCALE_ARCHIVE_2_27 \
  POMODOROUGH_PYTHON=/usr/bin/python3 \
  ./deploy/install.sh
```

For secure storage, also install `libsecret` in the Nix profile or use Flatpak
below. Enable a Secret Service provider in SteamOS Desktop Mode and unlock its
keyring. The user-local installer reports missing tooling without changing the
immutable system root.

### NixOS

Install the package directly from the tagged GitHub release:

```sh
nix profile install github:Pomodoro-Everywhere/pomodorough-desktop/v0.63.0
```

The package wrapper includes `secret-tool` from `libsecret`. Enable a provider
in the desktop session, for example `services.gnome.gnome-keyring.enable = true;`
in the NixOS configuration, then log in again and unlock the keyring.

### Flatpak

Download and install the x86-64 bundle attached to the GitHub release:

```sh
curl -LO https://github.com/Pomodoro-Everywhere/pomodorough-desktop/releases/download/v0.63.0/Pomodorough-0.63.0-x86_64.flatpak
flatpak install --user ./Pomodorough-0.63.0-x86_64.flatpak
flatpak run me.egigoka.Pomodorough
```

The bundle is distributed only through GitHub Releases, not Flathub.
It includes `secret-tool` and permission to contact `org.freedesktop.secrets`.
The host desktop must still provide and unlock GNOME Keyring or a
Secret Service-enabled KWallet. No keyring provider runs inside the sandbox.

### Homebrew

```sh
brew tap egigoka/tap
brew trust --tap egigoka/tap
brew install pomodorough
```

The formula installs `pomodorough`, `pomodorough-cli`, and `pomodorough-tui`.

## Command line

The CLI operates on the same local state as the desktop application:

```sh
pomodorough-cli status
pomodorough-cli start focus --minutes 25
pomodorough-cli pause
pomodorough-cli resume
pomodorough-cli finish
pomodorough-cli cancel
pomodorough-cli clear
pomodorough-cli history --limit 10
```

Use `focus`, `short-break`, or `long-break` as the optional `start` phase. Add
`--json` to status, history, or timer actions for machine-readable output. Pass
`--data PATH` to use a separate SQLite database.

JSON failures exit with status 2, leave stdout empty, and write one object to
stderr with `version`, `code`, `type`, and `message` fields. Version 1 codes are
`invalid_arguments`, `invalid_action`, and `storage_error`.

## Terminal UI

```sh
pomodorough-tui
```

| Key | Action |
| --- | --- |
| `Space` | Start, pause, or resume |
| `f` | Finish current timer |
| `x` | Cancel current timer |
| `c` | Clear completed or cancelled timer |
| `1`, `2`, `3` | Select focus, short break, or long break |
| `+`, `-` | Adjust selected duration |
| `q` | Quit |

Use `pomodorough-tui --data PATH` to open a custom database.

## Synchronization

Local operations are durable before UI state changes. Signed-in clients submit
pending work through the authoritative sync endpoint and replay any remaining
operations over the returned canonical snapshot. An authenticated SSE stream
announces remote revisions immediately; periodic polling remains a fallback.

Task IDs derive from normalized titles, so deleting and recreating a task
restores its historical focus totals. Focus sessions may be assigned to an
active task or remain unassigned.

## Google sign-in

The production Google OAuth desktop client ID is bundled with the package;
no client secret is distributed. Authorization opens the system browser, uses
PKCE, and returns through a temporary loopback callback.

Override the OAuth configuration with either
`POMODOROUGH_GOOGLE_OAUTH_JSON` or this file:

```text
~/.config/pomodorough/google-oauth.json
```

Any replacement client ID must be present in the server's
`GOOGLE_NATIVE_CLIENT_IDS`. Linux refresh tokens use Secret Service with the
[Linux secure storage prerequisites](#linux-secure-storage). Missing tooling
or an unavailable provider blocks secure credential access with an actionable
error; it never enables a new plaintext file fallback.

## Error-reporting telemetry

Packaged releases report crashes and sync failures to Sentry through a
baked-in default DSN, so stability issues surface without configuration.
Each report carries the release version, the error, and a short breadcrumb
trail, and nothing else by design: tokens, invites, endpoint tickets,
emails, and user paths are stripped before upload, and Qt Session Replay
is not wired at all.

To opt out, use any one of:

- `POMODOROUGH_SENTRY_DISABLE=1`
- an empty `SENTRY_DSN` or `POMODOROUGH_SENTRY_DSN` (empty disables)
- `"disabled": true` in `~/.config/pomodorough/sentry.json`
  (`%APPDATA%\pomodorough\sentry.json` on Windows)

A custom endpoint can be set with `SENTRY_DSN`, `POMODOROUGH_SENTRY_DSN`,
or the `dsn` key in that same file. There is no in-app toggle; the
settings panel only covers timer preferences.

## Local data

| Data | Default location |
| --- | --- |
| Linux timer, tasks, history, settings, queues | `~/.local/share/pomodorough/pomodorough.sqlite3` |
| Windows timer, tasks, history, settings, queues | `%LOCALAPPDATA%\pomodorough\pomodorough.sqlite3` |
| Linux OAuth file fallback and override | `~/.config/pomodorough/` |
| Windows OAuth file fallback and override | `%APPDATA%\pomodorough\` |
| Linux installed virtual environment | `~/.local/share/pomodorough/venv` |
| Linux executable links | `~/.local/bin/` |

`XDG_DATA_HOME` and `XDG_CONFIG_HOME` are respected on Linux. Windows uses its
standard local and roaming application-data directories.

## Architecture

| Module | Responsibility |
| --- | --- |
| `ui.py` | Qt desktop interface, rendering, and revision-driven sync |
| `storage.py` | SQLite schema, migrations, queues, and canonical reconciliation |
| `network.py` | OAuth, token rotation, HTTP sync, and SSE revision stream |
| `shared_core.py` | Verified, thread-safe host for the pinned shared-core WASM ABI |
| `terminal.py` | Shared local timer operations for CLI and TUI clients |
| `cli.py` | Scriptable command-line interface |
| `tui.py` | Interactive terminal interface |

Existing Python reducer call sites remain active while shared-core parity is
validated through the adapter.

## Testing

```sh
uv run --frozen --with pytest==9.1.1 python -m pytest tests -v
python3 -m compileall -q src tests
uvx ruff check .
sh -n deploy/install.sh
```

## Shared experience contract

Navigation, timer-state language, account safety, completion guarantees,
accessibility, and localization semantics are defined in the
[cross-client experience contract](https://github.com/Pomodoro-Everywhere/pomodorough-server/blob/master/docs/client-experience-contract.md).

## Pomodorough projects

- [Server, Web/PWA, and synchronization](https://github.com/Pomodoro-Everywhere/pomodorough-server)
- [Apple](https://github.com/Pomodoro-Everywhere/pomodorough-apple)
- [Android](https://github.com/Pomodoro-Everywhere/pomodorough-android)
- [Desktop (this repository)](https://github.com/Pomodoro-Everywhere/pomodorough-desktop)

## License

Pomodorough is licensed under the GNU General Public License v3.0 or
later. See [LICENSE](LICENSE).
