# 构建 Windows 安装包（在仓库根目录执行）：
#   powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1 -SkipInstaller
# 产物：
#   dist\windows\xSgent\xSgent.exe            免安装目录版（桌面壳 + 后台服务 + 沙箱 helper 同一个 exe）
#   dist\windows\xSgent-Setup-<版本>.exe      Windows 安装包（按当前用户安装，无需管理员）
# 依赖：uv；NSIS 3（makensis.exe，默认 C:\Program Files (x86)\NSIS，可用 -Makensis 参数或 MAKENSIS 环境变量覆盖）。
# 建议使用 PowerShell 7（pwsh.exe）运行；Windows 自带的 Windows PowerShell 5.1 也能跑，但脚本开头会提示升级。

[CmdletBinding()]
param(
    [switch]$SkipInstaller,
    [string]$Makensis = $env:MAKENSIS
)

$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") {
    throw "只能在 Windows 上构建 Windows 安装包"
}

function Find-PwshExecutable {
    # 参考 codex（codex-rs/shell-command/src/powershell.rs）的探测顺序：
    # 1) 让 pwsh 自己报 $PSHOME，再拼出 pwsh.exe；2) PATH 里的 pwsh.exe；3) 默认安装目录。
    # 每个候选都实际跑一次 -NoLogo -NoProfile -Command "Write-Output ok" 验证可执行。
    param()
    $ErrorActionPreference = "Continue"
    $candidates = @()
    $psHomeOutput = & cmd.exe /D /C pwsh -NoProfile -Command '$PSHOME' 2>$null
    if ($LASTEXITCODE -eq 0 -and $psHomeOutput) {
        $psHomeDir = ($psHomeOutput | Select-Object -First 1).ToString().Trim()
        if ($psHomeDir) { $candidates += (Join-Path $psHomeDir "pwsh.exe") }
    }
    $command = Get-Command pwsh.exe -ErrorAction SilentlyContinue
    if ($command) { $candidates += $command.Source }
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles "PowerShell\7\pwsh.exe") }
    foreach ($candidate in $candidates) {
        if (-not $candidate -or -not (Test-Path -LiteralPath $candidate)) { continue }
        $probe = & $candidate -NoLogo -NoProfile -Command 'Write-Output ok' 2>$null
        if ($LASTEXITCODE -eq 0 -and ($probe -join "").Trim() -eq "ok") {
            return $candidate
        }
    }
    return $null
}

function Get-PowerShellVersionString {
    param([string]$Executable)
    $ErrorActionPreference = "Continue"
    $output = & $Executable -NoLogo -NoProfile -Command '$PSVersionTable.PSVersion.ToString()' 2>$null
    if ($LASTEXITCODE -eq 0 -and $output) {
        return ($output | Select-Object -First 1).ToString().Trim()
    }
    return $null
}

# 0. 环境提示：Windows 自带的 Windows PowerShell 5.1 能跑，但建议升级到 PowerShell 7
Write-Host "==> 当前 PowerShell $($PSVersionTable.PSVersion)（$($PSVersionTable.PSEdition)）"
if ($PSVersionTable.PSVersion.Major -lt 7) {
    $pwshPath = Find-PwshExecutable
    Write-Host ""
    Write-Host "提示：检测到当前是 Windows PowerShell $($PSVersionTable.PSVersion)，建议升级到 PowerShell 7 再构建。" -ForegroundColor Yellow
    if ($pwshPath) {
        $pwshVersion = Get-PowerShellVersionString $pwshPath
        if (-not $pwshVersion) { $pwshVersion = "7" }
        Write-Host "  已检测到 PowerShell $pwshVersion：$pwshPath" -ForegroundColor Yellow
        Write-Host "  可改用：pwsh -NoProfile -File scripts\build-windows.ps1" -ForegroundColor Yellow
    } else {
        Write-Host "  未检测到 pwsh.exe（PowerShell 7+）。安装：winget install --id Microsoft.PowerShell --source winget" -ForegroundColor Yellow
    }
    Write-Host "  （本次仍会继续用当前 PowerShell 5.1 构建）" -ForegroundColor Yellow
    Write-Host ""
} else {
    $pwshPath = (Get-Process -Id $PID).Path
    if ($pwshPath) { Write-Host "    $pwshPath" }
}

function Invoke-Checked {
    # uv / PyInstaller / NSIS 会把进度写到 stderr；Windows 自带 5.1 在
    # ErrorActionPreference=Stop 时会把 stderr 当成终止错误，所以这里放宽成只看退出码
    param([scriptblock]$Command)
    $global:LASTEXITCODE = 0
    $ErrorActionPreference = "Continue"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "命令失败（退出码 $LASTEXITCODE）"
    }
}

Set-Location (Split-Path -Parent $PSScriptRoot)

$version = ([string](Invoke-Checked { uv version --short })).Trim()
if (-not $version) { throw "读取版本号失败（uv version）" }
# 与 xsgent.spec 的 _version_tuple 一致，预发布后缀只保留在显示版本中。
$parts = @([regex]::Matches($version, '\d+') | Select-Object -First 3 | ForEach-Object { [int]$_.Value })
$version4 = (($parts + @(0, 0, 0))[0..2] -join '.') + '.0'
Write-Host "==> xSgent 版本 $version"

# 1. 同步依赖：desktop 额外依赖（托盘 + WebView2 窗口）+ packaging 依赖组（PyInstaller）
Write-Host "==> 同步依赖"
Invoke-Checked { uv sync --extra desktop --group packaging }

# 1.5 重新生成桌面图标，确保 exe 与安装包使用与网页一致的 .ico / tray.png
Write-Host "==> 生成桌面图标（xsgent.ico / tray.png）"
Invoke-Checked { uv run python packaging\windows\make_icons.py }

# 2. PyInstaller 冻结（onedir，窗口化 exe）
Write-Host "==> PyInstaller 冻结 dist\windows\xSgent"
Remove-Item -Recurse -Force "build\windows", "dist\windows\xSgent" -ErrorAction SilentlyContinue
Invoke-Checked {
    uv run --extra desktop --group packaging pyinstaller packaging\windows\xsgent.spec `
        --noconfirm --clean --distpath dist\windows --workpath build\windows
}
if (-not (Test-Path "dist\windows\xSgent\xSgent.exe")) {
    throw "PyInstaller 产物缺失：dist\windows\xSgent\xSgent.exe"
}
foreach ($requiredAsset in @(
    "dist\windows\xSgent\_internal\xsgent\__init__.py",
    "dist\windows\xSgent\_internal\xsgent\remote\host.py"
)) {
    if (-not (Test-Path $requiredAsset)) {
        throw "PyInstaller 产物缺少远端宿主源码：$requiredAsset（远程工作区连接将无法打包）"
    }
}
if ($SkipInstaller) {
    Write-Host "已生成 dist\windows\xSgent\xSgent.exe"
    exit 0
}

# 3. NSIS 生成安装包
if (-not $Makensis) { $Makensis = "C:\Program Files (x86)\NSIS\makensis.exe" }
if (-not (Test-Path $Makensis)) {
    throw "找不到 NSIS（makensis.exe）：$Makensis；可用 -Makensis 或 MAKENSIS 环境变量指定"
}
Write-Host "==> NSIS 生成安装包"
New-Item -ItemType Directory -Force "dist\windows" | Out-Null
Invoke-Checked {
    & $Makensis /INPUTCHARSET UTF8 "/DVERSION=$version" "/DVERSION4=$version4" "packaging\windows\xsgent.nsi"
}
Write-Host "已生成 dist\windows\xSgent-Setup-$version.exe"
