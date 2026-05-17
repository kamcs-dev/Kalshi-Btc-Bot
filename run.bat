@echo off
call .venv\Scripts\activate.bat

:loop
echo %DATE% %TIME% -- starting >> data\restarts.log
python main.py --window 45
set EXIT_CODE=%ERRORLEVEL%
echo %DATE% %TIME% -- exited with code %EXIT_CODE% >> data\restarts.log
if %EXIT_CODE%==2 (
    echo %DATE% %TIME% -- duplicate instance, closing >> data\restarts.log
    timeout /t 2 /nobreak >nul
    exit /b 2
)
echo %DATE% %TIME% -- restarting in 5s >> data\restarts.log
timeout /t 5 /nobreak >nul
goto loop
