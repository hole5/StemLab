@echo off
setlocal
cd /d "%~dp0"
set STEMLAB_MODE=saas
set STEMLAB_HOST=0.0.0.0
set STEMLAB_PORT=8770
set STEMLAB_SAAS_ROOT=%~dp0data\_saas
set STEMLAB_DATA=%~dp0data\_saas\_default
set STEMLAB_PUBLIC_URL=https://stemlab.aifk.uk
set STEMLAB_PUBLIC_HOST=stemlab.aifk.uk
set STEMLAB_NO_BROWSER=1
set PYTHONIOENCODING=utf-8
if exist "%~dp0runtime\python.exe" set PY=%~dp0runtime\python.exe
if not defined PY set PY=python
echo StemLab SaaS starting on http://127.0.0.1:%STEMLAB_PORT%/ (public: %STEMLAB_PUBLIC_URL%)
"%PY%" server.py
pause