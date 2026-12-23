param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 7860,
    [switch]$Setup
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$CoAgent = if ($env:COAGENT_DIR) { $env:COAGENT_DIR } else { Join-Path $RepoRoot ".coagent" }
$CacheRoot = Join-Path $CoAgent "cache"
$env:UV_CACHE_DIR = Join-Path $CacheRoot "uv"
$env:PIP_CACHE_DIR = Join-Path $CacheRoot "pip"
$env:HF_HOME = Join-Path $CacheRoot "huggingface"
$env:MODELSCOPE_CACHE = Join-Path $CacheRoot "modelscope"
$env:XDG_CACHE_HOME = Join-Path $CacheRoot "xdg"
$env:TRITON_CACHE_DIR = Join-Path $CacheRoot "triton"
$env:VLLM_CACHE_ROOT = Join-Path $CacheRoot "vllm"
$env:TMPDIR = Join-Path $CacheRoot "tmp"
$env:TEMP = $env:TMPDIR
$env:TMP = $env:TMPDIR
$env:PYTHONUTF8 = "1"

$ModelsDir = if ($env:COAGENT_MODELS_DIR) { $env:COAGENT_MODELS_DIR } else { Join-Path $CoAgent "models" }
New-Item -ItemType Directory -Force -Path $env:UV_CACHE_DIR, $env:PIP_CACHE_DIR, $env:HF_HOME, $env:MODELSCOPE_CACHE, $env:XDG_CACHE_HOME, $env:TRITON_CACHE_DIR, $env:VLLM_CACHE_ROOT, $env:TMPDIR, $ModelsDir, (Join-Path $CoAgent "logs") | Out-Null

# 优先复用仓库根 .venv（uv sync 生成），其次回退到轻量隔离环境 .coagent\venv
$DotVenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$CoAgentPy = Join-Path $CoAgent "venv\Scripts\python.exe"
if (-not $Setup -and (Test-Path $DotVenvPy)) {
    $Py = $DotVenvPy
} elseif (-not $Setup -and (Test-Path $CoAgentPy)) {
    $Py = $CoAgentPy
} else {
    Write-Host "[CoAgentOS] 初始化隔离环境 (.coagent\venv，不占用 C 盘)..." -ForegroundColor Cyan
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -3.11 "$RepoRoot\scripts\setup_env.py" --mode studio
    } else {
        python "$RepoRoot\scripts\setup_env.py" --mode studio
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Error "[CoAgentOS] 环境初始化失败 (exit $LASTEXITCODE)"
        exit $LASTEXITCODE
    }
    $Py = $CoAgentPy
}

if (-not (Test-Path $Py)) {
    Write-Error "[CoAgentOS] 未找到可用 Python 解释器: $Py"
    exit 1
}

Write-Host "[CoAgentOS] 启动 Studio: http://${BindHost}:${Port}" -ForegroundColor Green
& $Py -m sysdoctor_core.studio --host $BindHost --port $Port
exit $LASTEXITCODE
