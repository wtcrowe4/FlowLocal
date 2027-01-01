@echo off
REM Pre-downloads a speech model with retries. Run this if app.py fails to download.
REM   download_model.bat               Whisper
REM   download_model.bat cohere-2.0    or cohere-nano
cd /d "%~dp0"
call venv\Scripts\activate.bat
set HF_HUB_DISABLE_XET=1
set HF_HUB_ETAG_TIMEOUT=30

set FETCH=-c "from huggingface_hub import snapshot_download; snapshot_download('Systran/faster-distil-whisper-large-v3')"
if not "%~1"=="" set FETCH=cohere_stt.py %~1

for /L %%i in (1,1,5) do (
    echo === Download attempt %%i of 5 ===
    python %FETCH% && goto :done
    echo Attempt failed, retrying in 5 seconds...
    timeout /t 5 /nobreak >nul
)
echo All attempts failed. Check firewall/antivirus or try different network.
pause
exit /b 1

:done
echo.
echo === Model downloaded successfully. Run run.bat ===
pause
