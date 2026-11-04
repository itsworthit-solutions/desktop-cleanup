# Desktop Cleanup

A local web app that audits a Windows laptop for files that can go, and moves the ones you tick to the Recycle Bin.
Same look as the media queue dashboard. Pure Python standard library, no install.

## Run

```
run.cmd
```

It starts a server on `http://127.0.0.1:8766/` and opens the page. Close the console window to stop it.
`python app.py --no-browser` starts it without opening the browser. `CLEANUP_PORT=8770` changes the port.

## What it scans

| Category | What it looks for |
|---|---|
| System | Recycle Bin size, `hiberfil.sys`, `pagefile.sys` |
| Caches and temp | Temp folders, Windows Update cache, browser caches, shader caches, package caches, Resolve and Adobe caches |
| Downloads | Installers, archives, export folders, and files older than 60 days; `name (1).ext` duplicates |
| GoPro sidecars | `.LRV` and `.THM` files, grouped by folder |
| Export versions | Older video exports next to a newer one with the same base name |
| Duplicates | Same size and same content sample (first and last 1 MB) in Downloads and Videos |
| Already archived | Local video files that also exist on an archive drive with the same name and size |
| Large files | The 40 largest files under your user folder (informational) |

The Folders tab shows a size tree of your user folder and what grew since the previous scan.

## What it never does

- It never deletes permanently, with one exception you confirm separately: "Empty Recycle Bin" in the Manual steps tab.
  Everything else goes to the Recycle Bin, and each removal is written to a log (History tab).
- Cache and temp folders are recycled file by file. Files a running app holds open are skipped and listed, and the page
  explains each Windows error (file in use, access denied, path rejected) with what to do next.
- It never changes system settings silently. The Manual steps tab has buttons for the hibernation file and Disk Cleanup;
  they open the Windows administrator prompt, and you decide there.
- It never touches a file by itself. A scan only measures.

## Rules

The Rules tab stores standing decisions, for example "always skip `*.LRV`" or "never flag `C:\Users\me\Videos\vpc`".
A rule is a path prefix or a glob, with an action: `skip` hides the finding, `safe` / `review` / `keep` override the confidence.
"Always skip this" on a finding adds a rule in one click.

## Claude

The Claude review card at the top of the Findings tab sends the current findings to the Claude Code CLI in headless mode
(`claude -p`) and shows the answer as Markdown. It uses your Claude account (plan usage), not API credits.
Claude returns a verdict per finding (safe to recycle / keep / needs your answer), shown as pills on the rows, and a
"Select everything Claude says delete" button. When it needs context it asks multiple-choice questions; your answers go
back to the same CLI session (`--resume`) and, by default, are saved as context notes (Rules tab) that every later review receives.

The app looks for `claude` on the PATH, then for the copy bundled with the Claude desktop app, then `~/.local/bin/claude.exe`.
If the CLI reports "Not logged in", run the login once in a terminal (the Claude tab shows the exact command), then ask again.
You can also set `claude_path` in `%LOCALAPPDATA%\DesktopCleanup\config.json`.

## Data

Everything lives in `%LOCALAPPDATA%\DesktopCleanup\`: `snapshots\` (last 30 scans), `rules.json`, `config.json`, `undo.jsonl`.

## Files

- `scanner.py` – all scanners; also a CLI: `python scanner.py --summary --archive "D:\Vlog Footage"`
- `app.py` – HTTP server, Recycle Bin, rules, Claude CLI call
- `page.html` – the page
