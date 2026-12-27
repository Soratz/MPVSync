@echo off
rem Installs or updates the MPVSync addon for mpv. Double-click to run.
rem Works on its own too: without the rest of the repo it downloads the addon.
rem Portable mpv: drag mpv.exe or its folder onto this file.
setlocal DisableDelayedExpansion
title MPVSync installer
set "SOURCE=%~dp0client"
set "URL=https://raw.githubusercontent.com/Soratz/MPVSync/main/client"
set "CURL=%SystemRoot%\System32\curl.exe"

set "TARGET=%APPDATA%\mpv"
if defined MPV_HOME set "TARGET=%MPV_HOME%"
if "%~1"=="" goto :install

set "MPV=%~f1"
if /i "%~nx1"=="mpv.exe" set "MPV=%~dp1."
if not exist "%MPV%\mpv.exe" goto :no_mpv
if exist "%MPV%\portable_config\" set "TARGET=%MPV%\portable_config"

:install
echo Installing MPVSync to "%TARGET%"
if not exist "%TARGET%\scripts\" mkdir "%TARGET%\scripts" || goto :failed
if not exist "%TARGET%\script-opts\" mkdir "%TARGET%\script-opts" || goto :failed

call :get mpvsync.lua "%TARGET%\scripts\mpvsync.lua" || goto :failed
rem Never overwrite the user's settings.
if exist "%TARGET%\script-opts\mpvsync.conf" goto :done
call :get mpvsync.conf "%TARGET%\script-opts\mpvsync.conf" || goto :failed

:done
set "VERSION="
for /f tokens^=2^ delims^=^" %%V in ('findstr /b /c:"local VERSION" "%TARGET%\scripts\mpvsync.lua"') do set "VERSION=%%V"
echo.
if defined VERSION echo Installed MPVSync %VERSION%
echo Restart mpv, open a video and press Tab to join a room.
echo.
pause
exit /b 0

:no_mpv
echo There is no mpv.exe in "%MPV%".
goto :failed

:failed
echo.
echo MPVSync was not installed.
echo.
pause
exit /b 1

rem :get name destination - copy a file from the repo, or download it
:get
if exist "%SOURCE%\%~1" goto :copy
echo Downloading %~1
"%CURL%" -fsSL --proto =https -o "%~2.new" "%URL%/%~1" || goto :get_failed
move /y "%~2.new" "%~2" >nul
exit /b
:copy
copy /y "%SOURCE%\%~1" "%~2" >nul
exit /b
:get_failed
if exist "%~2.new" del "%~2.new"
exit /b 1
