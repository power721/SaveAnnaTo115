$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$uv = Get-Command uv -ErrorAction SilentlyContinue
if ($uv) {
    & $uv.Source run python -m app
    exit $LASTEXITCODE
}

$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $venvPython) {
    & $venvPython -m app
    exit $LASTEXITCODE
}

$python = Get-Command python -ErrorAction SilentlyContinue
if ($python) {
    & $python.Source -c 'import fastapi, httpx, uvicorn' 2>$null
    if ($LASTEXITCODE -eq 0) {
        & $python.Source -m app
        exit $LASTEXITCODE
    }
}

$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) {
    & $py.Source -3 -c 'import fastapi, httpx, uvicorn' 2>$null
    if ($LASTEXITCODE -eq 0) {
        & $py.Source -3 -m app
        exit $LASTEXITCODE
    }
}

Write-Error '未找到可用的依赖环境。请先安装 uv 并在项目目录运行 uv sync。'
exit 1
