@echo off
rem Opens mpv with the MPVSync test client. Drag a video onto this file.
rem It uses its own settings, so it can run next to your normal mpv.
setlocal DisableDelayedExpansion
title MPVSync test client
set "HERE=%~dp0"
set "MPV="
if exist "%HERE%mpv-path.txt" set /p MPV=<"%HERE%mpv-path.txt"
if defined MPV if exist "%MPV%" goto :start
set "MPV="
for /f "delims=" %%M in ('where $PATH:mpv.exe 2^>nul') do if not defined MPV set "MPV=%%M"
if defined MPV goto :start

:ask
echo Where is mpv.exe? Drag it into this window and press Enter.
set "MPV="
set /p "MPV="
if not defined MPV exit /b 1
set "MPV=%MPV:"=%"
if exist "%MPV%\mpv.exe" set "MPV=%MPV%\mpv.exe"
if not exist "%MPV%" goto :ask
>"%HERE%mpv-path.txt" echo %MPV%

:start
rem Offer the room that was joined last in the normal mpv.
if exist "%APPDATA%\mpv\mpvsync-last.json" copy /y "%APPDATA%\mpv\mpvsync-last.json" "%HERE%config\" >nul
start "" "%MPV%" "--config-dir=%HERE%config" %*
