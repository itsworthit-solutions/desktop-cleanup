# Contributing

Thanks for looking. This is a small personal tool, so keep it small.

- **Bugs**: open an issue with the Windows version, the Python version, what you clicked, and the text the app showed.
  If the console window printed a traceback, paste it.
- **New cache locations**: the list is `scan_junk()` in `scanner.py`. A pull request that adds a path with a one-line
  reason and a confidence (`safe`, `review`, `keep`) is welcome. Say which app creates the files.
- **Pull requests**: one change per PR. No new dependencies for the core app; the Anthropic SDK stays optional.
  Run `py -3 -m py_compile app.py scanner.py` before you push.
- **Style**: plain Python standard library, one HTML file, no build step.

No promise on response time. The tool is maintained while its author uses it.
