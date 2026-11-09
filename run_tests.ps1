# 预置层测试入口。任何一条失败都返回非 0。
$ErrorActionPreference = "Stop"

# 优先级：环境变量 > PATH 里的 python。
# 不把某一台机器的解释器路径焊死在仓库里。
$py = $env:PRESTAGE_PYTHON
if (-not $py) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $py = $cmd.Source }
}
if (-not $py) {
    throw "找不到 Python。请设置 PRESTAGE_PYTHON，或把 python 加进 PATH。"
}

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PYTHONPATH = $root
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

Push-Location $root
try {
    Write-Host "== 单元 + 安全测试 ==" -ForegroundColor Cyan
    & $py -m unittest discover -s tests -t .
    if ($LASTEXITCODE -ne 0) { throw "测试失败" }

    Write-Host ""
    Write-Host "== 出网守卫冒烟 ==" -ForegroundColor Cyan
    & $py tools\smoke_netguard.py
    if ($LASTEXITCODE -ne 0) { throw "出网守卫失效" }

    Write-Host ""
    Write-Host "全部通过。" -ForegroundColor Green
}
finally {
    Pop-Location
}
