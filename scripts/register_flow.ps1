# 투자 지도 수집 스케줄 (관리자 권한 불필요). AI 호출·주문 없음.
#   ArgusFlowNews : 매시 7분 — 언론·중앙은행 피드
#   ArgusFlowDaily: 06:30 · 20:30 — 종목 뉴스·공시·보고서·이익 전망·목표가·금리
#   실행:  powershell -ExecutionPolicy Bypass -File scripts\register_flow.ps1
#   해제:  Unregister-ScheduledTask -TaskName ArgusFlowNews, ArgusFlowDaily
param(
    [string]$MorningAt = "06:30",
    [string]$EveningAt = "20:30"
)

$vbs = Join-Path $PSScriptRoot "run_hidden.vbs"
$news = Join-Path $PSScriptRoot "run_flow_news.bat"
$daily = Join-Path $PSScriptRoot "run_flow_daily.bat"
foreach ($f in $vbs, $news, $daily) {
    if (-not (Test-Path $f)) { Write-Error "파일 없음: $f"; exit 1 }
}

function New-FlowAction([string]$bat) {
    New-ScheduledTaskAction -Execute "C:\Windows\System32\wscript.exe" -Argument "`"$vbs`" `"$bat`""
}

# 매시간 작업은 잠든 PC 를 깨우지 않는다(다음 회차가 이어 받는다). 하루 두 번짜리는 깨운다.
$newsSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$dailySet = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$hourly = New-ScheduledTaskTrigger -Once -At ((Get-Date).Date.AddMinutes(7)) `
    -RepetitionInterval (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName "ArgusFlowNews" -Action (New-FlowAction $news) -Trigger $hourly `
    -Settings $newsSet -Description "Argus investment map: hourly news feeds (no AI, no orders)" -Force | Out-Null

$twice = @((New-ScheduledTaskTrigger -Daily -At $MorningAt), (New-ScheduledTaskTrigger -Daily -At $EveningAt))
Register-ScheduledTask -TaskName "ArgusFlowDaily" -Action (New-FlowAction $daily) -Trigger $twice `
    -Settings $dailySet -Description "Argus investment map: outlook, targets, rates, filings, reports ($MorningAt, $EveningAt)" -Force | Out-Null

Write-Host "[OK] ArgusFlowNews (매시 7분) · ArgusFlowDaily ($MorningAt, $EveningAt)"
Write-Host "  해제: Unregister-ScheduledTask -TaskName ArgusFlowNews, ArgusFlowDaily"
Write-Host "  상태: argus flow-collect --status   로그: logs\flow.log"
