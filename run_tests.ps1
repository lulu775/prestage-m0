# 预置层测试入口。任何一条失败都返回非 0。
$ErrorActionPreference = "Stop"

$py = "C:\Users\Lenovo\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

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
