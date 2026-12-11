@echo off
setlocal
cd /d "%~dp0"

if not exist "venv\Scripts\activate.bat" (
    echo Virtual environment not found. Create it with: python -m venv venv
    exit /b 1
)

call "venv\Scripts\activate.bat"
set "ORDERPILOT_DEMO_MODE=false"
python -m streamlit run app.py
if errorlevel 1 (
    echo Failed to start OrderPilot. Activate the virtual environment and install requirements.txt.
    exit /b 1
)
