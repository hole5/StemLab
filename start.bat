@echo off
setlocal
title StemLab - Local Multitrack Studio
cd /d "%~dp0"

if not exist "server.py" (
  echo [ERROR] server.py not found. Please run this file inside D:\StemLab
  pause
  exit /b 1
)

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.10+ and check "Add to PATH".
  pause
  exit /b 1
)

python -c "import numpy" >nul 2>nul
if errorlevel 1 (
  echo First run: installing numpy ...
  python -m pip install numpy
)

rem lameenc = bundled LAME MP3 encoder, so MP3 export does not need ffmpeg
python -c "import lameenc" >nul 2>nul
if errorlevel 1 (
  echo First run: installing lameenc ^(MP3 encoder^) ...
  python -m pip install lameenc
)

rem mutagen = read / write audio tags (title, artist, album, cover art)
python -c "import mutagen" >nul 2>nul
if errorlevel 1 (
  echo First run: installing mutagen ^(audio tag library^) ...
  python -m pip install mutagen
)

rem ffmpeg decoder lives inside .\bin so no other software is required
if exist "bin\ffmpeg.exe" goto ffmpeg_ready
echo First run: fetching ffmpeg into .\bin ^(about 110 MB, one time^) ...
python tools\fetch_ffmpeg.py
:ffmpeg_ready

rem optional: Demucs neural stem separation (installed into its own venv-demucs)
if exist "venv-demucs\Scripts\python.exe" goto demucs_ready
python -c "import demucs" >nul 2>nul
if not errorlevel 1 goto demucs_ready
echo Note: Demucs not installed - stem separation uses the fast DSP engine.
echo       For studio-grade stems: double-click tools\install-demucs.bat
:demucs_ready

if not exist "samples\drums\kit.sfz" (
  if not exist "samples\kit-dirt" (
    echo Tip: no instrument library found.
    echo      Real instruments: python tools\fetch_instruments.py  ^(about 820 MB, one time^)
    echo      Fallback one-shots: python tools\fetch_samples.py
  )
)

echo Starting StemLab ...
echo URL: http://127.0.0.1:8770/
echo Keep this window open. Press Ctrl+C to stop.
echo.
python server.py
echo.
echo Server stopped.
pause
