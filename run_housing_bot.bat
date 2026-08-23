@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Missing .venv. Follow the setup steps in README.md first.
    exit /b 1
)

"%PYTHON%" housing_scraper.py >> run_log.txt 2>&1
if errorlevel 1 exit /b %errorlevel%

echo [%DATE% %TIME%] Processing new posts... >> run_log.txt
"%PYTHON%" process_new_posts.py >> run_log.txt 2>&1
if errorlevel 1 exit /b %errorlevel%

echo [%DATE% %TIME%] Run complete. >> run_log.txt
