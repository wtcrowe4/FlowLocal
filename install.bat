@echo off
REM install.bat          Whisper only
REM install.bat cohere   also installs the Cohere speech engines (NVIDIA GPU, about 3 GB)
REM Safe to run again on an existing install.
cd /d "%~dp0"
echo === FlowLocal install ===
where python >nul 2>nul || (echo Python not found. Install Python 3.11+ from python.org & pause & exit /b 1)

python -m venv venv
call venv\Scripts\activate.bat
python -m pip install --upgrade pip
set REQS=requirements.txt
if /i "%~1"=="cohere" set REQS=requirements-cohere.txt
pip install -r %REQS%
if errorlevel 1 (echo Install failed, see the messages above. & pause & exit /b 1)

echo.
echo === Done ===
echo Optional cleanup pass needs Ollama: https://ollama.com then run:
echo    ollama pull llama3.2:3b
echo.
echo Start the app with run.bat
pause
