@echo off
rem TACA says: taca-cli bootstrap for cmd.exe - the shell where the PowerShell
rem TACA says: one-liner fails with "'irm' is not recognized as an internal or
rem TACA says: external command", because irm/iex are PowerShell cmdlets.
rem TACA says: This file runs the PowerShell installer for you: it uses the
rem TACA says: taca-cli.ps1 sitting next to it when present (repo checkout),
rem TACA says: otherwise it downloads the latest one from GitHub (curl.exe
rem TACA says: first, PowerShell fallback for older Windows builds), then
rem TACA says: executes it with -ExecutionPolicy Bypass - affecting this run
rem TACA says: only, your execution policy is never changed.
rem TACA says: Usage:  taca-cli.cmd              install / reinstall
rem TACA says:         taca-cli.cmd update      re-fetch the latest code
rem TACA says:         taca-cli.cmd uninstall   remove everything it installed
rem TACA says:         taca-cli.cmd help        usage of the PowerShell script

setlocal EnableExtensions

set "TACA_RAW=https://raw.githubusercontent.com/lwceofounder-hub/taca-cli/main/taca-cli.ps1"
set "TACA_SCRIPT=%TEMP%\taca-cli-%RANDOM%.ps1"

if exist "%~dp0taca-cli.ps1" (
    echo ==^> Using the taca-cli.ps1 next to this file
    copy /y "%~dp0taca-cli.ps1" "%TACA_SCRIPT%" >nul
) else (
    echo ==^> Downloading taca-cli.ps1 from GitHub
    curl -fsSL "%TACA_RAW%" -o "%TACA_SCRIPT%.part"
    if exist "%TACA_SCRIPT%.part" move /y "%TACA_SCRIPT%.part" "%TACA_SCRIPT%" >nul
)

if not exist "%TACA_SCRIPT%" (
    rem TACA says: no curl.exe (pre-1803 Windows) or network error - let
    rem TACA says: PowerShell fetch the script instead
    powershell -NoProfile -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri '%TACA_RAW%' -OutFile '%TACA_SCRIPT%.part' -UseBasicParsing"
    if exist "%TACA_SCRIPT%.part" move /y "%TACA_SCRIPT%.part" "%TACA_SCRIPT%" >nul
)

if not exist "%TACA_SCRIPT%" (
    echo [X] Could not get taca-cli.ps1 - check your internet connection,
    echo [X] or download it manually and place it next to this file.
    del /q "%TACA_SCRIPT%.part" >nul 2>&1
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%TACA_SCRIPT%" %*

set "TACA_EC=%ERRORLEVEL%"
del /q "%TACA_SCRIPT%" >nul 2>&1
endlocal & exit /b %TACA_EC%
