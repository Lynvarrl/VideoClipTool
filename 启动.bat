@echo off
rem ===========================================================================
rem  视频裁剪拼接工具（剪辑 + 压缩）—— 双击启动
rem
rem  用法：
rem    1) 直接双击本文件；
rem    2) 把一个或多个视频拖到本图标上：单个直接载入压缩页，多个加入批量队列；
rem    3) 启动失败排查：在本目录运行  启动.bat --which
rem       只打印最终选中的 Python 解释器，不启动程序。
rem
rem  为什么要在意解释器：
rem    本机可能装了多个 Python，其中一部分没装 PySide6（比如某些软件自带的
rem    运行时，且可能排在 PATH 更前面）。用 pythonw 启动失败时不会显示任何
rem    报错，双击后表现为"什么也没发生"，所以这里先逐个探测、确认能 import
rem    PySide6，才交给它启动。
rem ===========================================================================
setlocal
cd /d "%~dp0"

if /i "%~1"=="--which" set "QUERY_ONLY=1"
set "PYW="

rem ---- 候选 1：项目内虚拟环境（如果你建了 .venv，它最该被优先使用）----
if not defined PYW if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import PySide6" >nul 2>&1
    if not errorlevel 1 set PYW="%~dp0.venv\Scripts\pythonw.exe"
)

rem ---- 候选 2：py 启动器注册的默认 Python（通常是手动安装的那份）----
if not defined PYW (
    py -3 -c "import PySide6" >nul 2>&1
    if not errorlevel 1 set PYW=pyw -3
)

rem ---- 候选 3：PATH 里的 python / pythonw ----
if not defined PYW (
    python -c "import PySide6" >nul 2>&1
    if not errorlevel 1 set PYW=pythonw
)

rem ---- 候选 4：常见安装位置兜底（py 启动器不可用时）----
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -c "import PySide6" >nul 2>&1
    if not errorlevel 1 set PYW="%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
)

if not defined PYW (
    echo.
    echo   [无法启动] 没找到已安装 PySide6 的 Python 解释器。
    echo.
    echo   程序依赖 PySide6。请在项目目录执行其一：
    echo       python -m pip install -r requirements.txt
    echo       py -3 -m pip install -r requirements.txt
    echo.
    echo   装好后重新双击本文件。若仍失败，运行  启动.bat --which
    echo   查看选中的解释器，或直接用   py -3 main.py   启动看报错。
    echo.
    pause
    exit /b 1
)

if defined QUERY_ONLY (
    echo %PYW%
    exit /b 0
)

start "" %PYW% "%~dp0main.py" %*
exit /b 0
