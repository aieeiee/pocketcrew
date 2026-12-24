@echo off
setlocal
title PocketCrew Workers
if not "%~1"=="" goto explicit
if not exist "%~dp0data\policy.json" goto explicit
"%~dp0crew-run.exe" watch --config "%~dp0data\policy.json"
goto result
:explicit
"%~dp0crew-run.exe" watch %*
:result
if errorlevel 1 (
  echo Could not start. Check the configuration, paths and permissions.
  pause
  exit /b 1
)
