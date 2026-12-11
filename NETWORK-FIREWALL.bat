@echo off
rem double-click = let other pcs on THIS network (same subnet only) open the game page in a browser. asks for admin itself.
rem   NETWORK-FIREWALL.bat             port 5000 only (browser players)
rem   NETWORK-FIREWALL.bat close       remove the rules again. do this when class is over.
rem applies on Private AND Public networks (school wi-fi is usually Public). nothing else is opened.
set "ACTION=%~1"
if "%ACTION%"=="" set "ACTION=open"
if /i not "%ACTION%"=="open" if /i not "%ACTION%"=="close" (
    echo usage: NETWORK-FIREWALL.bat [open ^| close]
    pause
    exit /b 1
)
net session >nul 2>&1
if errorlevel 1 (
    echo asking for administrator rights, click Yes on the prompt...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%ACTION%' -Verb RunAs"
    exit /b
)
if /i "%ACTION%"=="close" goto close
set "PORTS=5000"
powershell -NoProfile -Command "Get-NetFirewallRule -DisplayName 'RPS class game*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule; New-NetFirewallRule -DisplayName 'RPS class game' -Direction Inbound -Protocol TCP -LocalPort %PORTS% -Profile Private,Public -RemoteAddress LocalSubnet -Action Allow | Out-Null; Get-NetFirewallRule -DisplayName 'RPS class game*' | Select-Object DisplayName,Enabled,Profile | Format-Table -AutoSize"
echo.
echo opened port(s) %PORTS% for this network's subnet only. when class is over run NETWORK-FIREWALL.bat close
if /i not "%~2"=="quiet" pause
exit /b
:close
powershell -NoProfile -Command "Get-NetFirewallRule -DisplayName 'RPS class game*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule"
echo closed: the class game rules are removed.
if /i not "%~2"=="quiet" pause
