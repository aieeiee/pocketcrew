@echo off
setlocal
title PocketCrew
"%~dp0crew-dashboard.exe" --open %*
if errorlevel 1 (
  echo Could not start PocketCrew. Check the data path and local port.
  pause
  exit /b 1
)
