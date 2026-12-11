@echo off
rem double-click when class is over: removes the firewall rule so other pcs can no longer reach the game. asks for admin.
call "%~dp0NETWORK-FIREWALL.bat" close
