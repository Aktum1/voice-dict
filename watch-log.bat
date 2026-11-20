@echo off
cd /d "%~dp0"
title dictate.log - live view, safe to close
powershell -NoExit -NoLogo -NoProfile -File "%~dp0watch-log.ps1"
