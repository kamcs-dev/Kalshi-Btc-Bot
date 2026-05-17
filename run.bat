@echo off
call .venv\Scripts\activate.bat

REM Prevent duplicate launches via a lockfile + python-process check.
REM
REM On entry:
REM   - If no lockfile: create it, proceed.
REM   - If lockfile exists AND a python.exe is actually running: refuse to launch.
REM   - If lockfile exists but NO python.exe is running: stale lockfile (last bot
REM     crashed or was killed). Delete it and proceed.

set LOCKFILE=data\bot.lock

if exist %LOCKFILE% (
    tasklist /FI "IMAGENAME eq python.exe" 2>NUL | findstr /I "python.exe" >NUL
    if not errorlevel 1 goto refuse
    tasklist /FI "IMAGENAME eq python3.13.exe" 2>NUL | findstr /I "python3.13.exe" >NUL
    if not errorlevel 1 goto refuse
    REM No python running — lockfile is stale.
    echo %DATE% %TIME% -- stale lockfile found, no python running, removing >> data\restarts.log
    del %LOCKFILE%
)

REM Create the lockfile.
echo %DATE% %TIME% > %LOCKFILE%

:loop
echo %DATE% %TIME% -- starting >> data\restarts.log
python main.py --window 45
echo %DATE% %TIME% -- exited with code %ERRORLEVEL%, restarting in 5s >> data\restarts.log
timeout /t 5 /nobreak >nul
goto loop

:refuse
echo %DATE% %TIME% -- another bot is running, refusing to launch >> data\restarts.log
echo Another bot instance is already running. Exiting.
timeout /t 10
exit /b 1
