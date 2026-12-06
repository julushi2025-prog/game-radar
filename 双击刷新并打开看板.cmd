@echo off
setlocal DisableDelayedExpansion
set "INDIE_RADAR_LAUNCHER=%~f0"
powershell.exe -NoLogo -NoProfile -Command "$s=[IO.File]::ReadAllText($env:INDIE_RADAR_LAUNCHER,[Text.Encoding]::UTF8);$m=[regex]::Match($s,'(?m)^# RADAR-POWERSHELL\r?$'); & ([scriptblock]::Create($s.Substring($m.Index+$m.Length)))"
exit /b %errorlevel%
# RADAR-POWERSHELL
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetDirectoryName($env:INDIE_RADAR_LAUNCHER)
$board = Join-Path $root '赛事雷达看板.html'
$clock = [Diagnostics.Stopwatch]::StartNew()
$limitMs = 14000
$budget = 10
$warning = ''

# Windows 可能在认证网络或代理上报告离线，因此离线模式仍短暂尝试联网。
try {
    $connected = [Net.NetworkInformation.NetworkInterface]::GetIsNetworkAvailable()
    if ($connected) {
        $networkManager = [Activator]::CreateInstance([type]::GetTypeFromCLSID([guid]'DCB00C01-570F-4A9B-8D69-199FDBA5723B'))
        try { $connected = $networkManager.IsConnectedToInternet }
        finally { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($networkManager) }
    }
    if (!$connected) { $limitMs = 4000; $budget = 1 }
} catch {}

function Invoke-LocalProcess($executable, $arguments, $maxWaitMs) {
    $remaining = [int][Math]::Min($maxWaitMs, $limitMs - $clock.ElapsedMilliseconds)
    if ($remaining -lt 1) { throw '刷新等待时间已到。' }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $executable
    $info.Arguments = $arguments
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.EnvironmentVariables['PYTHONIOENCODING'] = 'utf-8'
    $info.EnvironmentVariables['PYLAUNCHER_ALLOW_INSTALL'] = ''
    $p = New-Object Diagnostics.Process
    $p.StartInfo = $info
    try {
        [void]$p.Start()
        $outTask = $p.StandardOutput.ReadToEndAsync()
        $errTask = $p.StandardError.ReadToEndAsync()
        if (!$p.WaitForExit($remaining)) {
            # 关闭本次运行创建的进程及其子进程。
            if (!$p.HasExited) { & "$env:SystemRoot\System32\taskkill.exe" /PID $p.Id /T /F 2>$null | Out-Null }
            [void]$p.WaitForExit(1000)
            throw '刷新超时，保留上次看板。'
        }
        [pscustomobject]@{ Code = $p.ExitCode; Output = $outTask.Result.Trim(); Errors = $errTask.Result.Trim() }
    } finally { $p.Dispose() }
}

function Find-Python {
    # 先排除 Windows 提供的 Microsoft Store 占位别名，再检查可执行解释器。
    foreach ($name in @('python.exe','python3.exe')) {
        $cmd = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (!$cmd -or $cmd.Path -like '*\Microsoft\WindowsApps\*') { continue }
        $check = Invoke-LocalProcess $cmd.Path '-c "import sys; print(sys.executable if sys.version_info >= (3, 9) else str())"' 1200
        if ($check.Code -eq 0 -and $check.Output -and [IO.File]::Exists($check.Output)) { return $check.Output }
    }
    $py = Get-Command 'py.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) {
        $list = Invoke-LocalProcess $py.Path '-0p' 1500
        foreach ($line in ($list.Output -split '\r?\n')) {
            if ($line -match '(?i)([a-z]:\\.*?python(?:3(?:\.\d+)?)?\.exe)\s*$') {
                $candidate = $matches[1]
                if ([IO.File]::Exists($candidate)) {
                    $check = Invoke-LocalProcess $candidate '-c "import sys; print(sys.version_info >= (3, 9))"' 1200
                    if ($check.Code -eq 0 -and $check.Output -eq 'True') { return $candidate }
                }
            }
        }
    }
    $uv = Get-Command 'uv.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($uv) {
        $found = Invoke-LocalProcess $uv.Path 'python find --offline --no-python-downloads ">=3.9"' 1600
        if ($found.Code -eq 0 -and [IO.File]::Exists($found.Output)) { return $found.Output }
    }
    return $null
}

try {
    Write-Host '正在检查赛事来源…'
    $pythonPath = Find-Python
    if (!$pythonPath) { throw '未找到 Python 3.9 或更高版本。安装 Python 后可联网更新。' }
    $result = Invoke-LocalProcess $pythonPath "-X utf8 update_events.py --budget $budget" $limitMs
    if ($result.Code -ne 0) {
        if ($result.Errors) { Write-Host $result.Errors }
        throw '更新脚本未能完成。'
    }
    Write-Host '更新完成，各来源结果已记入看板。'
} catch {
    $warning = $_.Exception.Message
    Write-Warning ($warning + ' 将打开本地缓存。')
}
if (![IO.File]::Exists($board)) {
    Write-Warning ('未找到看板文件 ' + $board)
    if ($env:INDIE_RADAR_NO_OPEN -ne '1') { Start-Sleep -Seconds 3 }
    exit 1
}
if ($env:INDIE_RADAR_NO_OPEN -eq '1') { Write-Host ('OPEN ' + $board) }
else {
    Start-Process -FilePath $board
    if ($warning) { Start-Sleep -Seconds 2 }
}
exit 0
