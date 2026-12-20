@echo off
chcp 65001 >nul
title PigHoush Farm
rem Farmer console: start / open / status / stop / log tail. Port comes from config.json.
pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\farm-console.ps1"
if errorlevel 1 pause