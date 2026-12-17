# Desktop Cleanup

[![Buy me a coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-FFDD00?style=for-the-badge&logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/andrewjoji)
[![Website](https://img.shields.io/badge/andrewjoji.com-111111?style=for-the-badge&logo=googlechrome&logoColor=white)](https://andrewjoji.com)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-0A66C2?style=for-the-badge&logo=data:image/svg%2bxml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAyNCAyNCI+PHJlY3Qgd2lkdGg9IjI0IiBoZWlnaHQ9IjI0IiByeD0iNCIgZmlsbD0iI2ZmZiIvPjx0ZXh0IHg9IjMiIHk9IjE4LjUiIGZvbnQtZmFtaWx5PSJBcmlhbCxIZWx2ZXRpY2Esc2Fucy1zZXJpZiIgZm9udC13ZWlnaHQ9ImJvbGQiIGZvbnQtc2l6ZT0iMTciIGZpbGw9IiMwQTY2QzIiPmluPC90ZXh0Pjwvc3ZnPg==)](https://www.linkedin.com/in/andrewjoji)
[![GitHub](https://img.shields.io/badge/GitHub-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/AndrewJoji)
[![License: MIT](https://img.shields.io/badge/License-MIT-3DA639?style=for-the-badge)](LICENSE)

A small local web app for Windows that finds files you can probably delete, asks Claude to double-check, and moves
what you tick to the Recycle Bin. Nothing more.

- Pure Python standard library. No install step, no build, no telemetry. One `run.cmd`.
- Never deletes permanently. Everything goes to the Recycle Bin and is logged, so you can undo.
- Claude reviews the findings and gives a verdict per item: safe to recycle, keep, or "I need to ask you something".
  It works with your Claude subscription through the Claude Code CLI, or with an Anthropic API key.
- Live progress while it works, plain-English explanations when Windows refuses something, and a Manual steps tab
  for the things an app should not do silently (empty the Recycle Bin, clear a running browser's cache, turn off hibernation).

Made by [Andrew Joji](https://andrewjoji.com) for his own laptop and shared as is. If it frees some space for you,
you are welcome to [buy me a coffee](https://buymeacoffee.com/andrewjoji).

## Let Claude set it up for you

You do not need technical skill. Claude downloads the app, starts it and opens it. You only answer its questions.

1. Open Claude Code, or the **Code** tab in the [Claude desktop app](https://claude.com/download).
2. Copy the prompt below and paste it in. The copy button is in the top right corner of the box.
3. Press Enter, then answer Claude's questions.

```text
Set up the Desktop Cleanup app on this Windows PC for me.
I am not technical. Use plain words, do one step at a time, and tell me what you are about to do.

Rules:
- Ask me before each download and each install. Say what it is and where it comes from,
  then wait for my yes.
- Never delete a file. Never move or overwrite a file that was on this PC before you started.
  If a folder or file is already there, stop and ask me.
- Never ask for, type or store a password or an API key. If one is needed, tell me where I
  type it myself.
- Do not recycle or clean anything for me. I choose that myself in the app.
- If you cannot run commands on this PC, say so and give me the steps one at a time instead.

Steps:
1. Check for Python 3.10 or newer with `py -3 --version`. If it is missing, ask me, then run
   `winget install Python.Python.3.13`.
2. Download the app from https://github.com/itsworthit-solutions/desktop-cleanup into a new
   folder `desktop-cleanup` in my user folder. Use `git clone` if git is installed. If not,
   download https://github.com/itsworthit-solutions/desktop-cleanup/archive/refs/heads/main.zip
   and extract it. The app folder is the folder that holds `run.cmd`.
3. Start the app in its own window, so it keeps running after you finish: in PowerShell, use
   `Start-Process` on `run.cmd`. My browser opens http://127.0.0.1:8766. Check that the page
   answers.
4. Read `SETUP_WITH_CLAUDE.md` in the app folder and continue from its step 4: connect Claude,
   ask me which folders to scan, and run the first scan.
5. When you finish, tell me in a few lines what the page shows, that a double-click on
   `run.cmd` starts the app again, and that the app stops when I close its window.
```

What you can count on:

- **Nothing is deleted permanently.** The app moves only the files you tick, and only to the Recycle Bin, so you can
  put them back. A scan only measures. The one exception is the **Empty Recycle Bin** button, which asks you first.
- **Claude asks first.** The prompt tells Claude to ask before each download and never to delete a file.
- **No telemetry.** The app does not report on you. Only the file names and sizes you choose to send go to Claude,
  never what is inside a file.

What you need: a PC with Windows 10 or 11, and a Claude plan that includes Claude Code (Pro or Max as of November
2026, see [which plans work](#option-a-claude-code-cli-uses-your-subscription)).

No Claude Code? Paste the same prompt into a normal Claude chat. A chat cannot work on your PC, so it gives you the
steps one at a time. Readers who prefer to do it by hand: see [Quick start](#quick-start).

To start the app again later, double-click `run.cmd` in the `desktop-cleanup` folder. To stop the app, close the black
window that opened with it.

## Contents

- [Let Claude set it up for you](#let-claude-set-it-up-for-you)
- [Screenshots](#screenshots)
- [Quick start](#quick-start)
- [Connect Claude](#connect-claude)
- [What it scans](#what-it-scans)
- [What it never does](#what-it-never-does)
- [Rules and context notes](#rules-and-context-notes)
- [Configuration](#configuration)
- [Privacy](#privacy)
- [Limitations](#limitations)
- [Support and maintenance](#support-and-maintenance)
- [License](#license)

## Screenshots

**Findings with Claude's review.** One scan, then Ask Claude. The summary leads with the biggest wins, every finding
gets a verdict pill, and the red button appears only once Claude has no open questions.

![Findings tab with the Claude review card](docs/findings-claude.png)

**Verdicts on each row.** Green "Claude: safe to recycle" pills, a "partly done" badge where locked files were skipped,
and a hand icon on items that need a manual step. The filter box narrows the list.

![Findings rows with verdict pills](docs/findings-rows.png)

**Recycle with live progress.** Confirm first, then a progress bar with the file count, bytes freed, the current file,
a status per item, and a Stop button.

| Confirm | Progress | Result |
|---|---|---|
| ![Confirm dialog](docs/recycle-confirm.png) | ![Progress dialog](docs/recycle-progress.png) | ![Result dialog](docs/recycle-result.png) |

**Manual steps.** Things the app will not do by itself get their own card with buttons: open the browser's
Delete browsing data page, recycle a cache once the browser is closed, empty the Recycle Bin, turn hibernation off
through the Windows admin prompt.

![Manual steps tab](docs/manual-steps.png)

**Folders and History.** A size tree of the user folder with growth since the previous scan, and a log of every scan
and every recycle attempt with its result code.

| Folders | History |
|---|---|
| ![Folders tab](docs/folders.png) | ![History tab](docs/history.png) |

**Setup.** Pick the Claude connection, test it, and set the scan folders. Opens by itself on the first run.

![Setup tab](docs/setup.png)

## Quick start

This is the manual setup. To hand the setup to Claude, use
[Let Claude set it up for you](#let-claude-set-it-up-for-you) at the top of this page.

Requirements: Windows 10 or 11, Python 3.10 or newer, and a Claude account (see [Connect Claude](#connect-claude)).

1. Install Python from [python.org](https://www.python.org/downloads/) or with `winget install Python.Python.3.13`.
2. Get the app:

   ```
   git clone https://github.com/itsworthit-solutions/desktop-cleanup
   ```

   No git? Download the [ZIP](https://github.com/itsworthit-solutions/desktop-cleanup/archive/refs/heads/main.zip) and extract it.
3. Double-click `run.cmd`. A console window opens, and your browser opens `http://127.0.0.1:8766/`.
   Close the console window to stop the app.
4. The **Setup** tab opens on the first run. Choose how the app reaches Claude, press **Test connection**, and tell it
   which folders to scan. Press **Done, show findings**.

   The app is on your PC but you want Claude to do this step? Press **Copy setup prompt** in the Setup tab and paste
   the prompt into Claude Code. The prompt is [SETUP_WITH_CLAUDE.md](SETUP_WITH_CLAUDE.md). It tells the agent to ask
   before it installs anything and never to handle your API key: you paste the key into the Setup tab yourself.
5. Press **Scan now**. A big user folder takes a few minutes. Then press **Ask Claude**.

`python app.py --no-browser` starts the server without opening a browser. `CLEANUP_PORT=8770` changes the port.

## Connect Claude

The app sends your findings to Claude and shows the answer. It can reach Claude in two ways. Pick one in the Setup tab.

### Option A: Claude Code CLI (uses your subscription)

This uses the Claude Code command-line tool on your own account. Reviews count against your plan's usage limits,
not against API credits. This is the default.

1. Install Claude Code from [claude.com/claude-code](https://claude.com/claude-code). The Claude desktop app bundles a
   copy of the CLI; the standalone install also works.
2. Sign in once. Open a terminal and run:

   ```
   claude login
   ```

   If PowerShell says it cannot find `claude`, use the full path in quotes with `&` in front, for example
   `& "C:\Users\you\AppData\Local\Claude-Data\...\claude.exe" login`. The Setup tab shows the path it found.
3. Check it: `claude -p "Reply with OK"` prints OK.
4. In the Setup tab, choose **Claude Code CLI**, press **Save**, then **Test connection**.

The app looks for `claude` on the PATH, then for the copy bundled with the Claude desktop app, then in `~\.local\bin`.
If it finds none, paste the full path to `claude.exe` into the Setup tab.

**Which plans work** (as of November 2026; check [claude.com/pricing](https://claude.com/pricing) for the current rules):

| Plan | Claude Code CLI | What to expect |
|---|---|---|
| Free | Not included | Use Option B (API key) instead |
| Pro | Yes | Fine for occasional reviews. A review of a few hundred findings is one request; each answer round and each "Tell me more" is one more. Shared with your other Claude Code use. |
| Max | Yes | Same, with much higher limits |

### Option B: Anthropic API key (pay per use)

For people without a subscription, or who want the cost on a separate bill. You pay per token through
[console.anthropic.com](https://console.anthropic.com).

1. Install the SDK once:

   ```
   py -3 -m pip install anthropic
   ```

   Then restart the app (close the console window, run `run.cmd` again).
2. Create a key at [console.anthropic.com/settings/keys](https://console.anthropic.com/settings/keys).
3. In the Setup tab, choose **Anthropic API key**, paste the key, press **Save**, then **Test connection**.
   The key is stored only in your local config file (`%LOCALAPPDATA%\DesktopCleanup\config.json`). You can instead set
   the `ANTHROPIC_API_KEY` environment variable before starting the app and leave the field empty.
4. Optional: change the model. The default is `claude-opus-5-5`. `claude-sonnet-5-5` is cheaper and good enough for this job.

What it costs: a review sends every finding as a short JSON line plus your notes. A few hundred findings is in the
order of ten to fifty thousand input tokens and a short reply. At the prices published on
[claude.com/pricing](https://claude.com/pricing) that is cents per review on Sonnet and tens of cents on Opus.
Your console shows the exact spend.

**Want an agent to switch you to the API?** Tell Claude Code: "In Desktop Cleanup, switch Claude to API mode with model
claude-sonnet-5-5; I will paste the key myself." The steps are in section 4b of
[SETUP_WITH_CLAUDE.md](SETUP_WITH_CLAUDE.md), including the `curl` calls it can use.

### What Claude does with the findings

Claude gets each finding's id, category, path, size, the app's reason and confidence, plus your standing context notes.
It never gets file contents. It answers with a verdict per finding and, when something depends on what only you know,
multiple-choice questions. Your answers go back in the same session, and by default they are saved as context notes so
the next review does not ask again. **Tell me more about these files** asks for background on one question without
changing the verdicts. Claude only recommends. The app recycles only what you tick and confirm.

## What it scans

| Category | What it looks for |
|---|---|
| System | Recycle Bin size, `hiberfil.sys`, `pagefile.sys` |
| Caches and temp | Temp folders, Windows Update cache, browser caches, shader caches, package manager caches (pip, npm, Yarn, NuGet, Gradle, Maven), DaVinci Resolve and Adobe media caches, crash dumps, `C:\Windows.old` |
| Downloads | Installers, archives, cloud-export folders, and files older than N days; `name (1).ext` duplicates |
| GoPro sidecars | `.LRV` and `.THM` files, grouped by folder |
| Export versions | Older video exports next to a newer one with the same base name (`cut v1.mp4` beside `cut v2.mp4`) |
| Duplicates | Same size and same content sample (first and last 1 MB) in the duplicate folders |
| Already archived | Local video files that also exist on an archive drive with the same name and size |
| Large files | The 40 largest files under your user folder (informational) |

Each finding has a confidence: **safe** (re-creatable or redundant), **review** (look first), or **info**.
The Folders tab shows a size tree of your user folder and what grew since the previous scan.
The History tab keeps the last 30 scans and the full recycle log.

To add a cache location, edit `scan_junk()` in `scanner.py` (one line per path) or open a pull request.

## What it never does

- It never deletes permanently. Ticked items go to the Recycle Bin, and each removal is written to the log.
  The one exception is **Empty Recycle Bin** in the Manual steps tab, which asks you separately.
- It never recycles a whole cache folder in one go. Cache and temp folders are recycled file by file; files a
  running app holds open are skipped and listed, and the page explains each Windows error (file in use, access denied,
  path too long) with what to do next.
- It never changes system settings silently. Hibernation and Disk Cleanup have buttons in the Manual steps tab; they open
  the Windows administrator prompt, and you decide there.
- It never touches a file during a scan. A scan only measures.
- It never sends anything anywhere except the findings you choose to send to Claude.

## Rules and context notes

The Rules tab stores standing decisions. A rule is a path prefix or a glob (`*.LRV`, `C:\Users\me\Videos\old-*`) with an
action: `skip` hides the finding, `safe` / `review` / `keep` override the confidence. "Always skip this" on a finding
adds a rule in one click.

Context notes are facts Claude receives with every review ("the Projects folder is my working copy; the D drive is the
archive"). Your answers to Claude's questions land here. Edit or remove them any time.

## Configuration

Everything lives in `%LOCALAPPDATA%\DesktopCleanup\`:

| File | What |
|---|---|
| `config.json` | Scan folders and the Claude connection (see [config.example.json](config.example.json)) |
| `rules.json` | Standing rules |
| `context.json` | Context notes for Claude |
| `snapshots\` | The last 30 scans |
| `undo.jsonl` | Everything the app moved to the Recycle Bin |
| `claude_last.json` | The last Claude review, so it survives a restart |

Keys in `config.json`:

| Key | Default | Meaning |
|---|---|---|
| `claude_mode` | `cli` | `cli` (Claude Code, subscription) or `api` (Anthropic API key) |
| `claude_path` | auto | Full path to `claude.exe` when it is not found automatically |
| `anthropic_api_key` | env var | API key for `api` mode. Leave out to use `ANTHROPIC_API_KEY` |
| `claude_model` | `claude-opus-5-5` | Model for `api` mode |
| `media_roots` | Videos, Downloads | Folders checked for sidecars, export versions, and archived copies |
| `duplicate_roots` | Downloads, Videos | Folders checked for duplicates |
| `archive_roots` | none | Archive drives to compare media against |
| `downloads_min_age_days` | 60 | Age before a Downloads file is flagged |
| `tree_roots`, `tree_depth` | user folder, 3 | The size tree |

The Setup tab edits all of these. Deleting the folder resets the app.

## Privacy

- The server listens on `127.0.0.1` only. Other machines cannot reach it. There is no login, so anyone with an account
  on the same PC who can open the page can use it.
- The only outside connection is the one to Claude, and only when you press **Ask Claude**, **Send answers**,
  **Tell me more**, or **Test connection**. What is sent: file paths, names, sizes, the app's reasons, your question, your
  notes and answers. Never file contents.
- In CLI mode the request goes through Claude Code under your account and Anthropic's consumer terms. In API mode it
  goes to the Anthropic API under the API terms. Read both before you send paths you consider sensitive.
- The API key, if you use one, is stored in plain text in your local `config.json`. Treat that folder like a password file.

## Limitations

- **Windows only.** The Recycle Bin, drive, and hibernation calls are Windows shell APIs.
- **Heuristics, not certainty.** "Safe" means the app believes the files are re-creatable. Look at the path before you
  tick, read Claude's reason, and keep an eye on the Recycle Bin for a few days after a big cleanup.
- **Recycle Bin size limit.** Windows deletes a file permanently when it is larger than the Recycle Bin's maximum size
  for that drive. The app refuses such files and tells you; raise the limit in the Recycle Bin's Properties if you want
  to recycle them.
- **Scope.** It scans your user folder, known cache locations, and the folders you configure. It does not scan other
  users, Program Files, or the whole system drive.
- **One scan at a time, one review at a time.** Results are not shared between Windows accounts.
- **English only**, and the GoPro, DaVinci Resolve and Adobe rules reflect the author's setup. Other tools are easy to
  add in `scanner.py`.
- **Claude plan limits** apply in CLI mode; API cost applies in API mode. See [Connect Claude](#connect-claude).
- Reading the page requires a current browser (Chrome, Edge, Firefox).

## Support and maintenance

This tool is used and maintained by Andrew Joji for as long as he uses it. Bug reports and pull requests are welcome
on GitHub, with no promise on response time. See [CONTRIBUTING.md](CONTRIBUTING.md).

There is no warranty of any kind. You run it on your own files at your own risk; read the Recycle Bin before you empty it.

If the tool helped, a coffee is appreciated: [buymeacoffee.com/andrewjoji](https://buymeacoffee.com/andrewjoji).

## License

[MIT](LICENSE). Use it, change it, ship it, no strings beyond keeping the notice.

## Files

- `scanner.py` – all scanners, also a CLI: `python scanner.py --summary --archive "D:\Archive"`
- `app.py` – HTTP server, Recycle Bin, rules, Claude backends (CLI and API)
- `page.html` – the whole page
- `SETUP_WITH_CLAUDE.md` – the agent setup prompt
- `config.example.json` – every config key with an example value
