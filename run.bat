@echo off
call .venv\Scripts\activate.bat

REM Prevent duplicate launches: check directly if a python process is already
REM running. This is more reliable than a lockfile because it queries actual
REM OS state (no race condition with file creation).
REM
REM We add a brief random sleep at startup so two simultaneous Task Scheduler
REM launches don't both pass the check at the same instant.

REM Random sleep 1-15 seconds to stagger simultaneous launches.
set /a SLEEP_SECS=%RANDOM% %% 15 + 1
echo Staggering startup by %SLEEP_SECS%s to avoid race with parallel launches...
timeout /t %SLEEP_SECS% /nobreak >nul

REM Check if any python is already running bot code.
tasklist /V /FI "IMAGENAME eq python.exe" 2>NUL | findstr /I "main.py" >NUL
if not errorlevel 1 goto refuse
tasklist /V /FI "IMAGENAME eq python3.13.exe" 2>NUL | findstr /I "main.py" >NUL
if not errorlevel 1 goto refuse

REM No duplicate found — start the watchdog loop.
:loop
echo %DATE% %TIME% -- starting >> data\restarts.log
python main.py --window 45
echo %DATE% %TIME% -- exited with code %ERRORLEVEL%, restarting in 5s >> data\restarts.log
timeout /t 5 /nobreak >nul
goto loop

:refuse
echo %DATE% %TIME% -- another bot process detected, refusing to launch >> data\restarts.log
echo Another bot instance is already running. Exiting.
timeout /t 10
exit /b 1
