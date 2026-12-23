@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul 2>&1

rem CoAgentOS Studio one-click Windows launcher.
rem Uses delayed expansion and goto labels so paths with spaces, CJK characters,
rem or parentheses (e.g. "D:\Development project(...)\CoAgentOS") never break cmd.exe.

set "APP_DIR=%~dp0"
if "!APP_DIR:~-1!"=="\" set "APP_DIR=!APP_DIR:~0,-1!"

set "DO_SELFTEST=0"
set "DO_SETUP=0"
set "OPEN_BROWSER=1"
set "START_PORT=7860"

:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="--self-test" (
  set "DO_SELFTEST=1"
  shift
  goto :parse_args
)
if /I "%~1"=="--setup" (
  set "DO_SETUP=1"
  shift
  goto :parse_args
)
if /I "%~1"=="--no-browser" (
  set "OPEN_BROWSER=0"
  shift
  goto :parse_args
)
if /I "%~1"=="--port" (
  set "START_PORT=%~2"
  shift
  shift
  goto :parse_args
)
if /I "%~1"=="--help" goto :show_help
if /I "%~1"=="-h" goto :show_help
echo [WARN] Unknown option ignored: %~1
shift
goto :parse_args

:show_help
echo Usage: Start-CoAgentOS.cmd [--self-test] [--setup] [--no-browser] [--port N]
echo   --self-test   Run scripts\self_test.py before starting Studio
echo   --setup       Force re-running scripts\setup_env.py --mode studio
echo   --no-browser  Do not automatically open the default browser
echo   --port N      Starting port on 127.0.0.1 (default: 7860)
exit /b 0

:args_done
set "COAGENT_DIR=!APP_DIR!\.coagent"
if defined COAGENT_DIR_OVERRIDE set "COAGENT_DIR=!COAGENT_DIR_OVERRIDE!"
set "COAGENT_MODELS_DIR=!COAGENT_DIR!\models"
set "UV_CACHE_DIR=!COAGENT_DIR!\cache\uv"
set "PIP_CACHE_DIR=!COAGENT_DIR!\cache\pip"
set "HF_HOME=!COAGENT_DIR!\cache\huggingface"
set "HUGGINGFACE_HUB_CACHE=!COAGENT_DIR!\cache\huggingface\hub"
set "MODELSCOPE_CACHE=!COAGENT_DIR!\cache\modelscope"
set "TORCH_HOME=!COAGENT_DIR!\cache\torch"
set "TRITON_CACHE_DIR=!COAGENT_DIR!\cache\triton"
set "VLLM_CACHE_ROOT=!COAGENT_DIR!\cache\vllm"
set "XDG_CACHE_HOME=!COAGENT_DIR!\cache\xdg"
set "TMPDIR=!COAGENT_DIR!\cache\tmp"
set "TEMP=!COAGENT_DIR!\cache\tmp"
set "TMP=!COAGENT_DIR!\cache\tmp"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

mkdir "!UV_CACHE_DIR!" "!PIP_CACHE_DIR!" "!HF_HOME!" "!HUGGINGFACE_HUB_CACHE!" "!MODELSCOPE_CACHE!" "!TORCH_HOME!" "!TRITON_CACHE_DIR!" "!VLLM_CACHE_ROOT!" "!XDG_CACHE_HOME!" "!TMPDIR!" "!COAGENT_MODELS_DIR!" "!COAGENT_DIR!\logs" "!COAGENT_DIR!\sessions" "!COAGENT_DIR!\runs" "!COAGENT_DIR!\sandbox" >nul 2>&1

set "VENV_DIR=!COAGENT_DIR!\venv"
set "VENV_PY=!VENV_DIR!\Scripts\python.exe"
set "USE_UV=0"
set "UV_BIN="
where uv >nul 2>&1
if errorlevel 1 goto :find_python
for /f "delims=" %%U in ('where uv') do if not defined UV_BIN set "UV_BIN=%%U"
set "USE_UV=1"

:find_python
set "BOOT_PY="
set "BOOT_ARGS="

rem Prefer uv-managed or existing Python 3.11/3.10; never allow WindowsApps stub or Python 3.12+.
py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,11) and 'WindowsApps' not in sys.executable else 1)" >nul 2>&1
if not errorlevel 1 (
  set "BOOT_PY=py"
  set "BOOT_ARGS=-3.11"
  goto :python_found
)
py -3.10 -c "import sys; raise SystemExit(0 if sys.version_info[:2]==(3,10) and 'WindowsApps' not in sys.executable else 1)" >nul 2>&1
if not errorlevel 1 (
  set "BOOT_PY=py"
  set "BOOT_ARGS=-3.10"
  goto :python_found
)
for /f "delims=" %%P in ('where python 2^>nul') do call :check_py_candidate "%%P"
if defined BOOT_PY goto :python_found
for /f "delims=" %%P in ('where python3 2^>nul') do call :check_py_candidate "%%P"
if defined BOOT_PY goto :python_found

if "!USE_UV!"=="1" goto :bootstrap_with_uv
echo.
echo [ERROR] Python 3.10 or 3.11 was not found ^(Python 3.12+ and WindowsApps stubs are unsupported by AIOS^).
echo   Install uv ^(recommended, auto-installs Python 3.11^): https://docs.astral.sh/uv/
echo   Or install Python 3.11.9: https://www.python.org/downloads/release/python-3119/
echo.
pause
exit /b 1

:check_py_candidate
if defined BOOT_PY goto :eof
set "CAND=%~1"
echo !CAND! | findstr /I /C:"Microsoft\WindowsApps" >nul
if not errorlevel 1 goto :eof
"!CAND!" -c "import sys; raise SystemExit(0 if (3,10)<=sys.version_info[:2]<(3,12) else 1)" >nul 2>&1
if errorlevel 1 goto :eof
set "BOOT_PY=!CAND!"
set "BOOT_ARGS="
goto :eof

:bootstrap_with_uv
echo [CoAgentOS] Bootstrapping isolated Python 3.11 environment via uv...
"!UV_BIN!" venv "!VENV_DIR!" --python 3.11
if errorlevel 1 "!UV_BIN!" venv "!VENV_DIR!" --python 3.10
if errorlevel 1 (
  echo [ERROR] Failed to create Python 3.11/3.10 virtualenv with uv.
  echo   See: https://docs.astral.sh/uv/
  pause
  exit /b 1
)
set "BOOT_PY=!VENV_PY!"
set "BOOT_ARGS="

:python_found
set "NEED_SETUP=!DO_SETUP!"
if not exist "!VENV_PY!" set "NEED_SETUP=1"
if "!NEED_SETUP!"=="0" (
  "!VENV_PY!" -c "import sys, pip, pydantic, requests, yaml, fastapi, uvicorn; raise SystemExit(0 if (3,10)<=sys.version_info[:2]<(3,12) else 1)" >nul 2>&1
  if errorlevel 1 set "NEED_SETUP=1"
)

if "!NEED_SETUP!"=="1" (
  echo [CoAgentOS] Setting up isolated Studio environment in .coagent\venv...
  if defined BOOT_ARGS (
    "!BOOT_PY!" !BOOT_ARGS! "!APP_DIR!\scripts\setup_env.py" --mode studio
  ) else (
    "!BOOT_PY!" "!APP_DIR!\scripts\setup_env.py" --mode studio
  )
  if errorlevel 1 (
    echo [ERROR] Environment setup failed. Review the output above.
    pause
    exit /b 1
  )
)

rem Guarantee pip is available inside .coagent\venv (uv venv omits pip by default).
"!VENV_PY!" -m pip --version >nul 2>&1
if not errorlevel 1 goto :pip_ok
echo [CoAgentOS] Installing pip inside .coagent\venv...
if "!USE_UV!"=="1" (
  "!UV_BIN!" pip install --python "!VENV_PY!" pip
) else (
  "!VENV_PY!" -m ensurepip --upgrade
)
if errorlevel 1 (
  echo [ERROR] Failed to install pip into .coagent\venv.
  pause
  exit /b 1
)

:pip_ok
if "!DO_SELFTEST!"=="1" (
  echo [CoAgentOS] Running self-test...
  "!VENV_PY!" "!APP_DIR!\scripts\self_test.py"
  if errorlevel 1 (
    echo [ERROR] Self-test reported failures. Fix them before launching Studio.
    pause
    exit /b 1
  )
)

set "PORT="
"!VENV_PY!" -c "import sys; exec('import socket\nh,s=sys.argv[1],int(sys.argv[2])\nfor p in range(s,s+100):\n k=socket.socket()\n try:\n  k.bind((h,p)); k.close(); print(p); break\n except OSError:\n  k.close()\nelse:\n k=socket.socket(); k.bind((h,0)); print(k.getsockname()[1]); k.close()')" 127.0.0.1 !START_PORT! > "!TMPDIR!\coagent_port.txt" 2>nul
if exist "!TMPDIR!\coagent_port.txt" (
  set /p PORT=<"!TMPDIR!\coagent_port.txt"
  del "!TMPDIR!\coagent_port.txt" >nul 2>&1
)
if not defined PORT set "PORT=!START_PORT!"

set "STUDIO_URL=http://127.0.0.1:!PORT!"
echo.
echo [CoAgentOS] Starting Studio at !STUDIO_URL!  ^(press Ctrl+C to stop^)
echo [CoAgentOS] Isolated data dir: !COAGENT_DIR!
echo.

if "!OPEN_BROWSER!"=="1" (
  start "" /b "!VENV_PY!" -c "import sys; exec('import time,urllib.request,webbrowser\nu=sys.argv[1]\nd=time.monotonic()+30\nwhile time.monotonic()<d:\n for p in sys.argv[2:]:\n  try:\n   if urllib.request.urlopen(u+p,timeout=1).status==200: webbrowser.open(u); raise SystemExit(0)\n  except Exception: pass\n time.sleep(0.3)')" "!STUDIO_URL!" /api/health /api/overview >nul 2>&1
)

pushd "!APP_DIR!" >nul
"!VENV_PY!" -m sysdoctor_core.studio --host 127.0.0.1 --port !PORT!
set "RC=!ERRORLEVEL!"
popd >nul
exit /b !RC!
