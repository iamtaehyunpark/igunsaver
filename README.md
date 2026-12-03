# igunsaver

Fast, safe Instagram saved-posts unsaver built on your real Google Chrome session.

Instagram's built-in **Select → Select All → Unsave** breaks across more than one page because it fires a huge burst of simultaneous mutations that trips Meta's anti-spam/rate-limiter (or silently rolls back on refresh). `igunsaver` solves this by combining:

- **Real Chrome + persistent session** (`~/.igunsaver/chrome-profile`): log in once manually (supports 2FA/passkeys, no passwords stored, genuine Chrome TLS/cookies).
- **Live GraphQL capture-and-replay**: clicks the real `Remove` bookmark button on post #1 once to capture Instagram's current live unsave mutation, then replays it in-browser via `fetch()` with **zero page loads**.
- **Continuous background discovery + concurrent wave deletion**: starts deleting as soon as 40+ posts are discovered while discovering the remaining saved posts continuously in the background, deleting in configurable concurrent waves (default `5` at once).
- **Automatic fail-pause & fresh-batch recovery**: immediately pauses for `--fail-pause` seconds on any failure/rate-limit and starts a fresh batch.
- **Start-point & keep-list controls**: `--skip-first`, `--start-from`, `--oldest-first`, `--keep-posts`, `--keep-file`, and `--keep-authors`.
- **Automatic JSON & CSV reports** saved to `./outputs` (or `$HOMEMADE_OUTPUT_DIR`).

---

## Prerequisites

- **macOS / Linux / Windows** with **Google Chrome** installed
- **Python 3.11+**
- **[uv](https://docs.astral.sh/uv/)** (`curl -LsSf https://astral.sh/uv/install.sh | sh` or `brew install uv`)

---

## Option 1: Run on CLI

### 1. Clone and install dependencies
```bash
git clone https://github.com/iamtaehyunpark/igunsaver.git
cd igunsaver
uv sync
```

### 2. Recommended first run (Dry Run + Backup)
```bash
uv run igunsaver --dry-run
```
A Google Chrome window will open. Log into Instagram once if prompted (your session stays saved in `~/.igunsaver/chrome-profile` for future runs). Dry-run mode exports a JSON + CSV backup of your saved posts to `./outputs/` without unsaving anything.

### 3. Unsave posts (fast streaming concurrent mode)
```bash
# Default: starts deleting at 40+ discovered posts, 5 at once, max 250 posts
uv run igunsaver

# Skip your newest 50 saved posts and delete the next 500
uv run igunsaver --skip-first 50 --max-posts 500

# Start deleting at a specific post (everything newer is untouched)
uv run igunsaver --start-from "https://www.instagram.com/p/CxYz123AbC/"

# Delete oldest saved posts first
uv run igunsaver --oldest-first --max-posts 250

# Protect specific posts, a keep-file (.txt/.csv/.json), or specific authors
uv run igunsaver \
  --keep-posts "CxYz123AbC,https://www.instagram.com/reel/Def456/" \
  --keep-file ./keep.txt \
  --keep-authors "nasa,natgeo"

# Tune concurrency & pacing (pause 120s immediately on any failure)
uv run igunsaver \
  --concurrency 5 \
  --min-delay 0.8 --max-delay 1.8 \
  --batch-size 50 --batch-pause 20 \
  --fail-pause 120 --max-fail-pauses 5
```

### CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--mode` | `auto` | `auto` (streaming capture-replay, falls back to UI), `api`, or `ui` (grid clicks) |
| `--dry-run` | `false` | Discover and export JSON/CSV backup without unsaving |
| `--max-posts` | `250` | Max posts to unsave in one run (`0` = unlimited) |
| `--concurrency` | `5` | Number of posts deleted simultaneously per wave (`1–15`) |
| `--skip-first` | `0` | Keep the first `N` saved posts before starting deletion |
| `--start-from` | `""` | Post URL, shortcode, or media ID to start deleting from |
| `--oldest-first` | `false` | Delete oldest saved posts first |
| `--keep-posts` | `""` | Comma-separated post URLs/shortcodes/IDs to never delete |
| `--keep-file` | `""` | Path to `.txt`, `.csv`, or `.json` file of posts to never delete |
| `--keep-authors` | `""` | Comma-separated Instagram usernames to never delete |
| `--min-delay` / `--max-delay` | `0.8` / `1.8` | Random jittered delay (seconds) between waves |
| `--batch-size` / `--batch-pause` | `50` / `20` | Cooldown pause (seconds) every `N` unsaves |
| `--fail-pause` / `--max-fail-pauses` | `120` / `5` | Pause immediately on failure before starting a fresh batch |
| `--profile-dir` | `~/.igunsaver/chrome-profile` | Persistent Chrome profile directory |
| `--username` | auto-detect | Optional Instagram username (used in `ui` mode) |
| `--login-timeout` | `300` | Seconds to wait for manual login if not signed in |

---

## Option 2: Run in Homemade (GUI)

`igunsaver` ships with a `homemade.toml` manifest and a custom GUI (`ui/index.html`) featuring **Set as Default** / **Reset Defaults** buttons, live progress & counters, streaming logs, and clickable report exports.

### 1. Download & Install Homemade
- **Download the macOS app** from GitHub Releases:
  👉 **[github.com/iamtaehyunpark/homemade/releases/latest](https://github.com/iamtaehyunpark/homemade/releases/latest)**
  Download the `.dmg` / `.app` archive, drag **Homemade.app** into `/Applications`, and launch it.
- *(Or build from source)*:
  ```bash
  git clone https://github.com/iamtaehyunpark/homemade.git
  cd homemade
  pnpm install
  pnpm tauri dev
  ```

### 2. Import & Run `igunsaver` in Homemade
1. Clone this repository:
   ```bash
   git clone https://github.com/iamtaehyunpark/igunsaver.git
   ```
2. Open **Homemade**, then either:
   - Drag the `igunsaver` folder onto the Homemade sidebar (or click **Add → Add folder…** and select `igunsaver`), **or**
   - Register it from the terminal via Homemade's CLI:
     ```bash
     homemade import /path/to/igunsaver
     homemade open igunsaver
     ```
3. Configure your options in the GUI (uncheck **Dry Run** when ready to actually unsave), optionally click **Set as Default** to remember your settings, and click **Run**.

---

## Development & Tests

```bash
uv run pytest -v
```
