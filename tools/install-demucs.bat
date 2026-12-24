@echo off
setlocal
title StemLab - Install Demucs (neural stem separation)
cd /d "%~dp0\.."

echo ============================================================
echo  Installing Demucs into a separate env: venv-demucs
echo  - Python 3.12 venv, about 400 MB download (torch included)
echo  - First separation also downloads htdemucs weights (~80 MB)
echo  - CPU mode works; a CUDA GPU is used automatically if present
echo ============================================================
echo.

where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python launcher "py" not found. Install Python 3.11 or 3.12 first.
  pause
  exit /b 1
)

if not exist "venv-demucs\Scripts\python.exe" (
  echo [1/3] Creating venv-demucs with Python 3.12 ...
  py -3.12 -m venv venv-demucs
  if errorlevel 1 (
    echo [ERROR] Could not create the venv. Is Python 3.12 installed? ^(py -0p^)
    pause
    exit /b 1
  )
) else (
  echo [1/3] venv-demucs already exists, reusing it.
)

echo [2/3] Installing demucs ...
"venv-demucs\Scripts\python.exe" -m pip install --upgrade pip
"venv-demucs\Scripts\python.exe" -m pip install demucs
if errorlevel 1 (
  echo.
  echo [ERROR] pip install failed. Check your network or proxy and retry.
  pause
  exit /b 1
)

echo [3/3] Verifying ...
"venv-demucs\Scripts\python.exe" -c "import demucs, torch; print('demucs ok | torch', torch.__version__, '| cuda', torch.cuda.is_available())"

echo.
echo Done. Restart StemLab ^(start.bat^); the Demucs engine will be enabled.
pause
