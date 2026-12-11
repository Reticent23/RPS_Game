@echo off
rem double-click once before PLAY.bat. checks for python, mosquitto, flask and paho-mqtt and installs only what is missing, if you say yes.
rem INSTALL.bat check = only list what is missing, install nothing.
setlocal
cd /d "%~dp0"
call :find_python
call :find_mosquitto
set "NEEDLIBS="
if not defined PY set "NEEDLIBS=1"
if defined PY %PY% -c "import flask, paho.mqtt.client as m; m.CallbackAPIVersion" >nul 2>&1 || set "NEEDLIBS=1"

if not defined PY echo missing: Python 3
if not defined MOSQ echo missing: Mosquitto
if defined NEEDLIBS echo missing: flask / paho-mqtt 2
if defined PY if defined MOSQ if not defined NEEDLIBS (
    echo everything is installed. double-click PLAY.bat.
    goto done
)
if /i "%~1"=="check" exit /b 1

set "ANSWER="
set /p "ANSWER=install the missing items now? [y/N] "
if /i not "%ANSWER%"=="y" (
    echo nothing was installed.
    goto done
)
if defined PY if defined MOSQ goto libs
where winget >nul 2>&1 || goto no_winget
if not defined PY winget install -e --id Python.Python.3.11
if not defined MOSQ winget install -e --id EclipseFoundation.Mosquitto
call :find_python
call :find_mosquitto

:libs
if not defined PY goto failed
if defined NEEDLIBS %PY% -m pip install -U flask "paho-mqtt>=2"
if errorlevel 1 goto failed
if not defined MOSQ goto failed
echo.
echo done. double-click PLAY.bat.
goto done

:no_winget
echo winget is not on this pc. install these by hand, then run INSTALL.bat again:
echo   https://www.python.org/downloads/
echo   https://mosquitto.org/download/
goto done

:failed
echo.
echo something did not install. read the messages above, then run INSTALL.bat again.

:done
pause
exit /b

:find_python
rem run it, don't just look for it: windows has a fake "python" that only opens the store
set "PY="
python -c "import sys; sys.exit(sys.version_info[0] != 3)" >nul 2>&1 && set "PY=python" && exit /b
py -3 -c "pass" >nul 2>&1 && set "PY=py -3" && exit /b
rem just installed: this window does not see the new PATH yet
if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set PY="%LocalAppData%\Programs\Python\Python311\python.exe"
exit /b

:find_mosquitto
set "MOSQ="
where mosquitto >nul 2>&1 && set "MOSQ=1"
if exist "C:\Program Files\mosquitto\mosquitto.exe" set "MOSQ=1"
exit /b
