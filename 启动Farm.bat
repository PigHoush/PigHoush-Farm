@echo off
chcp 65001 >nul
title PigHoush Farm
rem One click: start in background, open UI, print status. Port comes from config.json.
rem For start/stop/status/log, run FarmConsole.bat in the same folder.
rem Prefer PowerShell 7 (pwsh); Windows ships only 5.1, so fall back to powershell.
setlocal
set "PS=pwsh"
where pwsh >nul 2>nul || set "PS=powershell"
"%PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\farm-console.ps1" -Once
if errorlevel 1 pause