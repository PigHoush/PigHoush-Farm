@echo off
chcp 65001 >nul
title PigHoush Farm
rem Farmer console: start / open / status / stop / log tail. Port comes from config.json.
rem Prefer PowerShell 7 (pwsh); Windows ships only 5.1, so fall back to powershell.
setlocal
set "PS=pwsh"
where pwsh >nul 2>nul || set "PS=powershell"
"%PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\farm-console.ps1"
if errorlevel 1 pause