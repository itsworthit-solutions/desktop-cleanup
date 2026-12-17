# Set up Desktop Cleanup for me

You are an agent with access to this Windows PC (for example Claude Code, or any other agent that can run commands).
Set up the Desktop Cleanup app for the person you are helping. Work step by step, tell the person what you are about to do before each step that changes the system,
and ask before you install anything. Never ask for, type, or store a password or an API key yourself: when a key is
needed, tell the person where to paste it and wait.

Rules for the whole setup:

- Assume the person is not technical. Use plain words and do one step at a time.
- Ask before each download and each install. Say what it is and where it comes from, then wait for a yes.
- Never delete a file. Never move or overwrite a file that was on this PC before you started. If a folder or file is
  already there, stop and ask.
- Do not recycle or clean anything for the person. They choose that themselves in the app.
- If you cannot run commands on this PC (for example you are a chat without tools), say so and give the person these
  steps one at a time instead.

The app is a local Python web app. Repository: https://github.com/itsworthit-solutions/desktop-cleanup
It runs on http://127.0.0.1:8766 and keeps its data in `%LOCALAPPDATA%\DesktopCleanup`.

## 1. Check Python

Run `py -3 --version` (or `python --version`). The app needs Python 3.10 or newer, standard library only.

- If Python is missing or older: offer to install it with `winget install Python.Python.3.13` and run it only after a yes.
  Open a new terminal afterwards so the PATH is fresh.

## 2. Get the app

If this prompt was copied from a running app, the files are already on the PC: skip to step 3.
Otherwise ask where the person wants it (default: `%USERPROFILE%\desktop-cleanup`) and run:

```
git clone https://github.com/itsworthit-solutions/desktop-cleanup
```

If `git` is missing, download https://github.com/itsworthit-solutions/desktop-cleanup/archive/refs/heads/main.zip and extract it there.

## 3. Start the app

Run `run.cmd` in the app folder (it runs `py -3 app.py`). Start it in its own window, so it keeps running after you
finish: in PowerShell, use `Start-Process` on `run.cmd`. The console prints the URL and the data folder.
Open http://127.0.0.1:8766 in the browser. The Setup tab opens by itself on the first run.

Check the connection state without the browser:

```
curl -s http://127.0.0.1:8766/api/setup
```

`status.ready` tells you whether Claude is connected. `status.hint` says what is missing.

## 4. Choose how the app reaches Claude

Ask the person which they prefer:

- **Claude Code CLI (recommended)**: uses their Claude subscription (Pro or Max). No API key, no extra cost beyond the plan.
- **Anthropic API key**: pay per use. For people without a subscription, or who prefer separate billing.

### 4a. Claude Code CLI

1. Check it: `claude --version`. If it is missing, point the person to https://claude.com/claude-code and help with
   the install they choose (the desktop app bundles a CLI; the standalone CLI is also fine).
2. Sign in: the person runs `claude login` in a terminal themselves (it opens a browser). Wait for them to say it is done.
3. Verify: `claude -p "Reply with OK"` should print OK.
4. If the app still says "not found", find the executable (`where claude`, or inside
   `%LOCALAPPDATA%\Claude-Data\*\claude-code\*\*\claude.exe`) and save its path:

```
curl -s -X POST http://127.0.0.1:8766/api/config -H "Content-Type: application/json" -d "{\"claude_mode\":\"cli\",\"claude_path\":\"C:\\\\full\\\\path\\\\claude.exe\"}"
```

### 4b. Anthropic API key

1. Install the SDK: `py -3 -m pip install anthropic`, then restart the app (stop the console window, run `run.cmd` again).
2. Set the mode: `curl -s -X POST http://127.0.0.1:8766/api/config -H "Content-Type: application/json" -d "{\"claude_mode\":\"api\"}"`
3. Tell the person to create a key at https://console.anthropic.com/settings/keys and paste it into the "API key" field
   of the Setup tab, then press Save. Do not handle the key yourself. (Alternative they can do: set the
   `ANTHROPIC_API_KEY` environment variable before starting the app.)
4. Optional: a cheaper model. `claude-sonnet-5-5` costs less than the default `claude-opus-5-5`:
   `-d "{\"claude_model\":\"claude-sonnet-5-5\"}"` on the same endpoint.

## 5. Test the connection

```
curl -s -X POST http://127.0.0.1:8766/api/claude/test -d "{}"
```

`ok: true` means Claude answered. Otherwise `error` explains what to fix. Repeat step 4 until it passes.

## 6. Tell the app what to scan

Ask the person three questions, then save the answers:

1. Which folders hold their videos or big project files? (default: `Videos` and `Downloads`)
2. Do they keep an archive copy on another drive? If yes, which path? (files that also exist there are flagged "already archived")
3. After how many days is a file in Downloads old enough to flag? (default 60)

```
curl -s -X POST http://127.0.0.1:8766/api/config -H "Content-Type: application/json" -d "{\"media_roots\":[\"C:\\\\Users\\\\NAME\\\\Videos\"],\"archive_roots\":[\"D:\\\\Archive\"],\"downloads_min_age_days\":60,\"setup_done\":true}"
```

Use the person's real user folder (`echo %USERPROFILE%`). Double the backslashes inside the JSON.

## 7. First scan

Start it: `curl -s -X POST http://127.0.0.1:8766/api/scan -d "{}"`. A scan of a large user folder takes several minutes.
Poll `curl -s http://127.0.0.1:8766/api/status` until `scanning` is false. Then open the Findings tab with the person and
explain in a few lines:

- Nothing is deleted by a scan or by Claude. Only the red "recycle" actions move files, and only to the Recycle Bin.
- "Ask Claude" sends the findings (paths, sizes, reasons, never file contents) to Claude for a verdict per item.
- The Manual steps tab holds the things the app will not do by itself (Recycle Bin, browser caches, hibernation file).

Then tell the person that a double-click on `run.cmd` starts the app again, and that the app stops when they close
its window.

Stop here. Do not recycle anything on the person's behalf unless they ask for a specific item.
