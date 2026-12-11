@echo off
setlocal
cd /d "%~dp0"

if not exist "venv\Scripts\activate.bat" (
    echo Virtual environment not found. Create it with: python -m venv venv
    exit /b 1
)

call "venv\Scripts\activate.bat"
set "ORDERPILOT_DEMO_MODE=true"
set "ORDERPILOT_DATABASE_URL=sqlite:///data/orderpilot_demo.db"
python -m scripts.initialize_demo_data
if errorlevel 1 (
    echo Failed to initialize isolated demo data. No production database was selected.
    exit /b 1
)

python -m streamlit run app.py --server.headless true
if errorlevel 1 (
    echo Failed to start OrderPilot demo. Activate the virtual environment and install requirements.txt.
    exit /b 1
)
