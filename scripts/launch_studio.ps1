param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 7860,
    [switch]$Setup
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$CoAgent = Join-Path $RepoRoot ".coagent"
$env:UV_CACHE_DIR = Join-Path $CoAgent "cache\uv"
$env:PIP_CACHE_DIR = Join-Path $CoAgent "cache\pip"
$env:HF_HOME = Join-Path $CoAgent "cache\huggingface"
$env:MODELSCOPE_CACHE = Join-Path $CoAgent "cache\modelscope"
$env:PYTHONUTF8 = "1"

New-Item -ItemType Directory -Force -Path $env:UV_CACHE_DIR, $env:PIP_CACHE_DIR, $env:HF_HOME, $env:MODELSCOPE_CACHE, (Join-Path $CoAgent "models"), (Join-Path $CoAgent "logs") | Out-Null

$Py = Join-Path $CoAgent "venv\Scripts\python.exe"
if ($Setup -or -not (Test-Path $Py)) {
    Write-Host "[CoAgentOS] 初始化隔离环境 (.coagent\venv，不占用 C 盘)..." -ForegroundColor Cyan
    python "$RepoRoot\scripts\setup_env.py" --mode studio
}

Write-Host "[CoAgentOS] 启动 Studio: http://${BindHost}:${Port}" -ForegroundColor Green
& $Py -m sysdoctor_core.studio --host $BindHost --port $Port
