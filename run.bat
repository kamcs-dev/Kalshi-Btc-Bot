@echo off
call .venv\Scripts\activate.bat

:loop
echo %DATE% %TIME% -- starting >> data\restarts.log
python main.py --threshold 0.12 --window 45
echo %DATE% %TIME% -- exited with code %ERRORLEVEL%, restarting in 5s >> data\restarts.log
timeout /t 5 /nobreak >nul
goto loop
