@echo off
setlocal
title StemLab - switch demucs to CUDA torch
cd /d "%~dp0.."

if not exist "venv-demucs\Scripts\python.exe" (
  echo [ERROR] venv-demucs not found. Run tools\install-demucs.bat first.
  pause
  exit /b 1
)

echo Checking GPU with current torch ...
venv-demucs\Scripts\python.exe -c "import torch;print('torch',torch.__version__);print('cuda',torch.cuda.is_available())"

echo.
echo This downloads torch CUDA wheel about 2.5 GB and replaces the CPU build.
echo Keep this window open. It can take 20-60 minutes on a slow line.
echo.
set /p GO=Type Y to continue:
if /i not "%GO%"=="Y" (
  echo Cancelled.
  pause
  exit /b 0
)

set HF_ENDPOINT=https://hf-mirror.com
venv-demucs\Scripts\python.exe -m pip install --no-cache-dir --force-reinstall torch --index-url https://download.pytorch.org/whl/cu126

echo.
echo Verifying ...
venv-demucs\Scripts\python.exe -c "import torch;print('torch',torch.__version__);print('cuda',torch.cuda.is_available());print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'no gpu')"
echo.
echo Done. Restart server.py to pick it up. StemLab will use GPU automatically.
pause
