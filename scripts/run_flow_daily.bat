@echo off
REM run_hidden.vbs passes no arguments, so each schedule has its own entry file.
call "%~dp0run_flow.bat" daily
exit /b %ERRORLEVEL%
