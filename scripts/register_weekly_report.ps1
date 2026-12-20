# 0-F 주간 리포트 스케줄 (관리자 권한 불필요).
#   기본: 토요일 09:00 (US 금요일 세션 마감 뒤)
#   실행:  powershell -ExecutionPolicy Bypass -File scripts\register_weekly_report.ps1
#   해제:  Unregister-ScheduledTask -TaskName ArgusWeeklyReport
param(
    [string]$At = "09:00"
)

$bat = Join-Path $PSScriptRoot "run_weekly_report.bat"
$vbs = Join-Path $PSScriptRoot "run_hidden.vbs"
if (-not (Test-Path $bat)) { Write-Error "run_weekly_report.bat 없음: $bat"; exit 1 }
if (-not (Test-Path $vbs)) { Write-Error "run_hidden.vbs 없음: $vbs"; exit 1 }

$action = New-ScheduledTaskAction -Execute "C:\Windows\System32\wscript.exe" `
    -Argument "`"$vbs`" `"$bat`""
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Unregister-ScheduledTask -TaskName "ArgusWeeklyReport" -Confirm:$false -ErrorAction SilentlyContinue

$tr = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday -At $At
Register-ScheduledTask -TaskName "ArgusWeeklyReport" -Action $action -Trigger $tr `
    -Settings $settings `
    -Description "Argus 0-F weekly report (sleeve rebuild + signals + weekly_report.md) Sat $At" -Force | Out-Null

Write-Host "[OK] ArgusWeeklyReport (Saturday $At)"
Write-Host "  해제: Unregister-ScheduledTask -TaskName ArgusWeeklyReport"
Write-Host "  로그: logs\weekly_report.run.log"
Write-Host "  산출: data\weekly_report.md · data\reports\weekly_YYYY-MM-DD.md"
