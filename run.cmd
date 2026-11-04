@echo off
rem Desktop Cleanup: start the local server and open the page.
cd /d "%~dp0"
py -3 app.py %*
