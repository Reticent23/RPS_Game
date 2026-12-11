@echo off
rem double-click = start the whole game hidden and open the scoreboard. it prints the link for other pcs on your network (run NETWORK-FIREWALL.bat once so they can reach it). press Enter in this window to stop it all.
rem PLAY.bat stop = stop a game that was left running.
rem it asks first: B = browser (as before), T = play in this terminal (terminal_play.py).
if /i "%~1"=="stop" goto run
powershell -NoProfile -Command "if (Get-NetFirewallRule -DisplayName 'RPS class game' -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }"
if errorlevel 1 (
    echo opening the firewall for this network, click Yes on the prompt...
    powershell -NoProfile -Command "Start-Process -FilePath '%~dp0NETWORK-FIREWALL.bat' -ArgumentList 'open quiet' -Verb RunAs -Wait"
)
:run
set "PY=python"
python -c "pass" >nul 2>&1 || set "PY=py -3"
%PY% -c "pass" >nul 2>&1 || if exist "%LocalAppData%\Programs\Python\Python311\python.exe" set PY="%LocalAppData%\Programs\Python\Python311\python.exe"
rem no arguments = ask browser or terminal. with arguments (stop, --no-browser ...) it runs play.py exactly as before.
if not "%~1"=="" goto direct
echo.
echo How do you want to play?
echo   B = in the browser (same as before)
echo   T = here in this terminal
choice /c BT /n /t 20 /d B /m "Press B or T (browser if nothing is pressed in 20 s): "
if errorlevel 2 goto terminal
:direct
%PY% "%~dp0play.py" %*
if errorlevel 1 pause
goto :eof

:terminal
rem the game runs hidden like always, others can still join in the browser; you play in this window. q + Enter ends it.
%PY% "%~dp0play.py" start --no-browser --no-wait
if errorlevel 1 (
    pause
    goto :eof
)
%PY% "%~dp0terminal_play.py"
%PY% "%~dp0play.py" stop
