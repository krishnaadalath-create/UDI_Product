@echo off
rem Double-click (or run) to start the UDI backend for development. See start_dev.ps1.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_dev.ps1" %*
