@echo off
chcp 65001 >nul
REM claude 장기(1년) 인증 토큰 발급 - 30일마다 풀리는 claude.ai 로그인 대신 봇이 쓴다.
REM 봇은 .env 를 환경변수로 읽어 claude.exe 에 그대로 물려주므로 .env 에 넣기만 하면 된다.
setlocal
cd /d "%~dp0\.."

set "PY=%~dp0..\.venv\Scripts\python.exe"
for /f "usebackq delims=" %%i in (`"%PY%" scripts\which_claude.py`) do set "CEXE=%%i"
if not defined CEXE (
    echo [오류] 봇이 쓰는 claude.exe 를 찾지 못했습니다.
    pause
    exit /b 1
)

echo ============================================================
echo  봇이 실제로 사용하는 claude:
echo    %CEXE%
echo.
echo  브라우저 승인 후 sk-ant-oat01-... 토큰이 출력됩니다.
echo  그 토큰을 .env 에 아래 두 줄로 넣으세요(만료일은 오늘+1년):
echo.
echo    CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
echo    CLAUDE_CODE_OAUTH_TOKEN_EXPIRES=YYYY-MM-DD
echo.
echo  넣은 뒤 데몬 재기동(ArgusWatch) + python scripts\which_claude.py --check
echo  토큰은 비밀번호와 같습니다 - 채팅이나 커밋에 붙여넣지 마세요.
echo ============================================================
echo.
"%CEXE%" setup-token
echo.
pause
endlocal
