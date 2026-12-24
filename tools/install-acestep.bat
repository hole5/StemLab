@echo off
setlocal
title StemLab - install ACE-Step 1.5 (optional, big download)
cd /d "%~dp0.."

echo ============================================================
echo  ACE-Step 1.5 installer  (needs 12GB VRAM for good speed)
echo  Code dir : D:\ACE-Step-1.5
echo  Download : torch cu128 ~2.5GB + model ~6GB
echo  Disk     : about 12GB free on D:
echo ============================================================
echo.

if not exist "D:\ACE-Step-1.5\requirements.txt" (
  echo [ERROR] D:\ACE-Step-1.5 not found.
  echo Download https://github.com/ACE-Music/ACE-Step-1.5 and unzip to D:\ACE-Step-1.5
  pause
  exit /b 1
)

where py >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python launcher 'py' not found. Install Python 3.12 first.
  pause
  exit /b 1
)

echo Creating venv with Python 3.12 ...
py -3.12 -m venv "D:\ACE-Step-1.5\.venv"
if errorlevel 1 (
  echo [ERROR] Failed to create venv. Is Python 3.12 installed?
  pause
  exit /b 1
)

set PY=D:\ACE-Step-1.5\.venv\Scripts\python.exe
set HF_ENDPOINT=https://hf-mirror.com

"%PY%" -m pip install -U pip
echo.
echo Installing requirements (this is the long part) ...
"%PY%" -m pip install -r "D:\ACE-Step-1.5\requirements.txt"
if errorlevel 1 (
  echo [WARN] requirements had errors. torchao must be >=0.16,<0.17 for torch 2.7.1.
)

echo.
echo Installing ACE-Step package ...
"%PY%" -m pip install -e "D:\ACE-Step-1.5"

echo.
echo Verifying torch / cuda ...
"%PY%" -c "import torch;print('torch',torch.__version__);print('cuda',torch.cuda.is_available())"

echo.
echo ============================================================
echo  Done. Next steps:
echo   1) cd /d D:\ACE-Step-1.5
echo   2) start_api_server.bat        (models download on first run)
echo   3) StemLab - AI panel - base = http://127.0.0.1:8001
echo  If VRAM is under 6GB, only the 2B turbo DiT runs (LM off).
echo ============================================================
pause
