<#
  一键无人值守构建：准备环境 → 构建 67 个发布工程 → 失败自动诊断、修复、重试 → 发布预检。
  只负责构建和预检，不上传（上传仍然用 scripts\upload-release-assets.py）。

  这个脚本只负责找到可用的 Python 3（PATH 里可能没有），其余逻辑都在 scripts\build-v1.5-auto.py。
  可以用环境变量 WURSTBPLUS_PYTHON 指定 python.exe。

  用法：
    powershell -ExecutionPolicy Bypass -File scripts\build-v1.5-auto.ps1
    powershell -ExecutionPolicy Bypass -File scripts\build-v1.5-auto.ps1 NeoForge-1.20.4
    powershell -ExecutionPolicy Bypass -File scripts\build-v1.5-auto.ps1 --only-missing
    powershell -ExecutionPolicy Bypass -File scripts\build-v1.5-auto.ps1 --proxy http://127.0.0.1:7897
  多个参数也可以写在 -BuildArgs 里，用逗号分隔：-BuildArgs --plan,--only-missing

  其余参数（--jobs、--max-passes、--plan、--prepare-only 等）见 build-v1.5-auto.py 的文件头说明。
  日志在 build\release-v1.5-logs\_auto-build.log，汇总在 build\release-v1.5\_auto-build-report.txt。
#>
param(
    [string[]]$BuildArgs = @()
)

# 不用 CmdletBinding：这样直接跟在脚本名后面的参数会落在 $args 里，原样转给 Python。
# 用 -File 调用时逗号不会被拆成数组，所以这里按逗号和空白再拆一次。
$BuildArgs = @(@($BuildArgs) + @($args) | ForEach-Object { "$_" -split '[,\s]+' } | Where-Object { $_ })

$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'build-v1.5-auto.py'

function Test-Python($exe) {
    if (-not $exe -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) { return $false }
    # WindowsApps 下的 python.exe 可能是 0 字节的商店占位，运行它会弹出应用商店
    if ((Get-Item -LiteralPath $exe).Length -eq 0) { return $false }
    try {
        $version = & $exe --version 2>&1
        return ($LASTEXITCODE -eq 0 -and "$version" -match '^Python 3\.(\d+)' -and [int]$Matches[1] -ge 11)
    } catch { return $false }
}

$candidates = @()
if ($env:WURSTBPLUS_PYTHON) { $candidates += $env:WURSTBPLUS_PYTHON }
if ($env:LOCALAPPDATA) {
    $candidates += Join-Path $env:LOCALAPPDATA 'Programs\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\python\python.exe'
    $candidates += Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }
}
if ($env:ProgramFiles) {
    $candidates += Get-ChildItem -Path (Join-Path $env:ProgramFiles 'Python3*\python.exe') -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }
}
foreach ($name in 'python.exe', 'python3.exe') {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += $cmd.Source }
}

$python = $candidates | Where-Object { Test-Python $_ } | Select-Object -First 1
if (-not $python) {
    Write-Host '找不到可用的 Python 3.11+。请安装 Python，或用环境变量 WURSTBPLUS_PYTHON 指向 python.exe。' -ForegroundColor Red
    exit 2
}

Write-Host "Python: $python"
& $python -I $script @BuildArgs
exit $LASTEXITCODE
