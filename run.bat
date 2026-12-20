@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONPATH="
set "WINSKYDIVE_PREVIEW=1"
if not exist ".venv\Scripts\python.exe" (
    py -3.12 -m venv .venv || python -m venv .venv || goto :error
)
".venv\Scripts\python.exe" -c "import struct,sys;sys.exit(0 if sys.version_info[:2]==(3,12) and struct.calcsize('P')==8 else 1)" || goto :error
if not exist ".venv\live.ready" (
    echo Installing desktop and voice support...
    if exist "wheels\playwright-*.whl" (
        ".venv\Scripts\python.exe" -m pip install --no-index --find-links wheels --require-hashes -r requirements.txt -r browser.txt || goto :error
    ) else (
        ".venv\Scripts\python.exe" -m pip install --require-hashes --only-binary=:all: -r requirements.txt -r browser.txt || goto :error
    )
    ".venv\Scripts\python.exe" -c "import tkinter, PIL, sounddevice, sherpa_onnx, numpy" || goto :error
    echo ready>".venv\live.ready"
)
".venv\Scripts\python.exe" prepare.py || goto :error
".venv\Scripts\python.exe" run.py || goto :error
exit /b 0
:error
echo Please check Windows x64, Python 3.12 x64 and the extracted folder.
pause
exit /b 1
