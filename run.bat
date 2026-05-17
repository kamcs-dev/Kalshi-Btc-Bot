@echo off
call .venv\Scripts\activate.bat

REM Prevent duplicate launches.
REM If another run.bat is already running, refuse to start a second one.
REM We do this with a lockfile that's created on entry and removed on clean exit.

set LOCKFILE=data\bot.lock

if exist %LOCKFILE% (
    echo %DATE% %TIME% -- lockfile exists, another watchdog may be running >> data\restarts.log
    echo Another bot instance appears to be running ^(lockfile present^).
    echo If you are sure no other bot is running, delete data\bot.lock and try again.
    timeout /t 10
    exit /b 1
)

REM Create the lockfile with our PID.
echo %DATE% %TIME% > %LOCKFILE%

:loop
echo %DATE% %TIME% -- starting >> data\restarts.log
python main.py --window 45
echo %DATE% %TIME% -- exited with code %ERRORLEVEL%, restarting in 5s >> data\restarts.log
timeout /t 5 /nobreak >nul
goto loop
