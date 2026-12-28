# Flow Expert - Windows one-click deployment and guided onboarding.
# The only user-facing Windows script. It installs missing Python/Pillow into
# user/private locations, downloads the latest GitHub Release, verifies SHA256,
# and calls the package's own onboard.py. It never modifies, stops or restarts
# DSH/Hermes/Feishu-Doubao main programs or their configuration.
[CmdletBinding()]
param(
    [ValidateSet("", "doubao", "dsh", "hermes")][string]$Target = "",
    [string]$Repo = "Eagle-Yin/flow-expert",
    [string]$Version = "",
    [string]$Tag = "",
    [string]$ExpectedSha256 = "",
    [switch]$NoWait,
    [switch]$CheckDependenciesOnly
)
# render_release_assets.py replaces these three release literals together.  The
# checked-in template is deliberately unpinned; a published installer is not.
$PinnedVersion = ""
$PinnedTag = ""
$PinnedSha256 = ""
$PinnedArtifactManifestName = ""
$PinnedArtifactManifestSha256 = ""
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$env:PYTHONUTF8 = "1"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
trap { Write-Host "[ERROR] $($_.Exception.Message)"; exit 2 }

function Write-Info([string]$text) { Write-Host $text }
function Invoke-DownloadWithRetry([string]$uri, [string]$outFile) {
    for ($attempt = 1; $attempt -le 5; $attempt++) {
        try {
            Invoke-WebRequest -Uri $uri -OutFile $outFile -UseBasicParsing
            return
        } catch {
            $msg = $_.Exception.Message
            if ($msg -match '404|未找到|Not Found') {
                throw "下载地址不存在（404）：$uri。宿主主程序与流程专家prefix未被修改。"
            }
            if ($attempt -eq 5) {
                throw "网络不可达或抖动：下载失败（$msg）。宿主主程序与流程专家prefix未被修改；请稍后重试或更换网络。"
            }
            Write-Host "[下载] 第${attempt}次下载失败，2秒后重试：$msg"
            Start-Sleep -Seconds 2
        }
    }
}
function Invoke-ApiWithRetry([string]$uri, [hashtable]$headers) {
    for ($attempt = 1; $attempt -le 5; $attempt++) {
        try {
            return Invoke-RestMethod -Uri $uri -Headers $headers
        } catch {
            $msg = $_.Exception.Message
            if ($msg -match '404|未找到|Not Found') {
                throw "GitHub Release不存在或版本号错误（$msg）。请检查仓库/版本；宿主主程序与流程专家prefix未被修改。"
            }
            if ($attempt -eq 5) {
                throw "网络不可达或抖动：无法访问GitHub Release（$msg）。宿主主程序与流程专家prefix未被修改；请稍后重试或更换网络。"
            }
            Write-Host "[下载] 第${attempt}次访问失败，2秒后重试：$msg"
            Start-Sleep -Seconds 2
        }
    }
}

if (-not $Target -and $env:FLOW_EXPERT_TARGET) { $Target = $env:FLOW_EXPERT_TARGET.ToLowerInvariant() }
if (-not $Version -and $env:FLOW_EXPERT_VERSION) { $Version = $env:FLOW_EXPERT_VERSION }
if ($PinnedVersion) {
    # A rendered installer ignores ambient overrides: its release identity is
    # immutable input from the reviewed asset receipt, never "latest".
    $Version = $PinnedVersion
    $Tag = $PinnedTag
    $ExpectedSha256 = $PinnedSha256
}
if ($PinnedArtifactManifestName -or $PinnedArtifactManifestSha256) {
  if ($PinnedArtifactManifestName -notmatch '^flow-expert-[0-9A-Za-z._-]+\.artifact\.json$' -or
      $PinnedArtifactManifestSha256 -notmatch '^[0-9a-f]{64}$') {
    throw "固定制品清单身份无效，拒绝安装。"
  }
}
if (-not $Version) { $Version = "latest" }

Write-Host ""
Write-Host "================================================================"
Write-Host "  流程专家 Flow Expert - Windows 一键安装 + 自检 + 屏幕引导"
Write-Host "  本脚本只写流程专家自身目录和临时目录，不修改任何宿主主程序。"
Write-Host "================================================================"
if (-not $Target) {
    Write-Host ""
    Write-Host "请选择要部署的宿主环境（输入数字后回车）："
    Write-Host "  [1] 飞书客户端内置“豆包工作”模块（在线文档推荐；不要独立豆包桌面App）"
    Write-Host "  [2] DSH"
    Write-Host "  [3] Hermes"
    $choice = Read-Host "请输入 1、2 或 3"
    switch ($choice.Trim()) {
        "1" { $Target = "doubao" }
        "2" { $Target = "dsh" }
        "3" { $Target = "hermes" }
        default { Write-Host "[ERROR] 无效选择，请重新运行并输入 1、2 或 3。"; exit 2 }
    }
}
if ($Target -notin @("doubao", "dsh", "hermes")) { Write-Host "[ERROR] 宿主必须是 doubao、dsh 或 hermes。"; exit 2 }

function Invoke-PythonCheck([string]$exe, [string[]]$extra, [string]$code) {
    $previous = $ErrorActionPreference
    try {
        # Windows PowerShell 5 can turn native stderr (for example Python's
        # traceback for a missing optional module) into a terminating error
        # when ErrorActionPreference is Stop.  Probe failures are data here,
        # not unhandled exceptions, so the caller can print actionable guidance.
        $ErrorActionPreference = "Continue"
        & $exe @extra -c $code 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false } finally { $ErrorActionPreference = $previous }
}

function Test-PythonCandidate([string]$exe, [string[]]$extra) {
    if (-not $exe) { return $null }
    if (Invoke-PythonCheck -exe $exe -extra $extra -code "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 4)") {
        return [pscustomobject]@{ Exe = $exe; Extra = @($extra) }
    }
    return $null
}

function Find-Python {
    if ($env:FLOW_EXPERT_PYTHON) {
        $r = Test-PythonCandidate $env:FLOW_EXPERT_PYTHON @()
        if ($r) { return $r }
    }
    $localCandidates = @()
    foreach ($ver in @("Python315", "Python314", "Python313", "Python312", "Python311", "Python310")) {
        if ($env:LOCALAPPDATA) { $localCandidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\$ver\python.exe") }
        if ($env:ProgramFiles) { $localCandidates += (Join-Path $env:ProgramFiles "$ver\python.exe") }
        if (${env:ProgramFiles(x86)}) { $localCandidates += (Join-Path ${env:ProgramFiles(x86)} "$ver\python.exe") }
        $localCandidates += "C:\$ver\python.exe"
    }
    foreach ($p in $localCandidates) {
        if ($p -and (Test-Path $p)) {
            $r = Test-PythonCandidate $p @()
            if ($r) { return $r }
        }
    }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) { $r = Test-PythonCandidate $cmd.Source @(); if ($r) { return $r } }
    }
    $py = Get-Command py -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($py) { $r = Test-PythonCandidate $py.Source @("-3"); if ($r) { return $r } }
    return $null
}

function Install-PythonAndRediscover {
    Write-Host "[依赖] 未检测到 Python 3.10+，正在引导安装官方 Python 3.13（仅当前用户，不修改宿主程序）..."
    $winget = Get-Command winget -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($winget) {
        try {
            Write-Host "[依赖] 尝试 winget 官方源安装 Python 3.13（--scope user）..."
            & $winget.Source install -e --id Python.Python.3.13 --scope user --accept-package-agreements --accept-source-agreements --disable-interactivity
            Write-Host "[依赖] winget 返回码：$LASTEXITCODE"
        } catch { Write-Host "[依赖] winget 安装失败，将尝试 python.org 官方安装器：$($_.Exception.Message)" }
        $found = Find-Python
        if ($found) { return $found }
    }
    $url = "https://www.python.org/ftp/python/3.13.1/python-3.13.1-amd64.exe"
    $installer = Join-Path ([IO.Path]::GetTempPath()) "flow-expert-python-3.13.1-amd64.exe"
    try {
        Write-Host "[依赖] 下载官方 Python 安装器：$url"
        Invoke-DownloadWithRetry $url $installer
        Write-Host "[依赖] 静默安装到当前用户目录（InstallAllUsers=0，Include_pip=1）..."
        $args = '/quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=1 Include_test=0'
        $proc = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru
        Write-Host "[依赖] Python 安装器退出码：$($proc.ExitCode)"
    } catch { Write-Host "[依赖] 自动安装失败：$($_.Exception.Message)" }
    $found = Find-Python
    if ($found) { return $found }
    Write-Host "[DEPENDENCY_MISSING] 未能自动安装 Python 3.10+。请打开官方页面 https://www.python.org/downloads/windows/ 安装（勾选 Add python.exe to PATH），然后重新运行本脚本。"
    exit 2
}

$found = Find-Python
if ($CheckDependenciesOnly) {
    if (-not $found) {
        Write-Host "[DEPENDENCY_MISSING] Python 3.10+ is required. Install with: winget install -e --id Python.Python.3.13 --scope user ; or https://www.python.org/downloads/windows/ ; then rerun this script."
        exit 2
    }
    if (-not (Invoke-PythonCheck -exe $found.Exe -extra $found.Extra -code "import PIL")) {
        Write-Host "[DEPENDENCY_MISSING] Pillow is required. Run: & '$($found.Exe)' $($found.Extra -join ' ') -m pip install --upgrade Pillow"
        exit 3
    }
    Write-Host "[DEPENDENCY_OK] Python 3.10+ and Pillow are available: $($found.Exe)"
    exit 0
}
if (-not $found) { $found = Install-PythonAndRediscover }
if (-not $found) { Write-Host "[ERROR] Python 3.10+ 不可用。"; exit 2 }
Write-Host "[依赖] Python 3.10+ 可用：$($found.Exe)"

# Private environment owned by Flow Expert; avoids changing host/global Python packages.
if ($env:FLOW_EXPERT_VENV) { $VenvRoot = $env:FLOW_EXPERT_VENV } else { $VenvRoot = Join-Path $HOME ".flow-expert\python-env" }
$VenvPy = Join-Path $VenvRoot "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path $VenvRoot) | Out-Null
        & $found.Exe @($found.Extra) -m venv --system-site-packages $VenvRoot
    } catch { Write-Host "[依赖] 创建私有venv失败，将尝试使用现有Python：$($_.Exception.Message)" }
}
$runPy = $found.Exe
$runExtra = @($found.Extra)
if (Test-Path $VenvPy) { $runPy = $VenvPy; $runExtra = @() }
& $runPy @runExtra -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 4)" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Host "[DEPENDENCY_MISSING] Python 环境不可用（版本低于3.10或损坏）。请安装官方 Python 3.10+ 后重跑。"; exit 2 }
if (-not (Invoke-PythonCheck -exe $runPy -extra $runExtra -code "import PIL")) {
    Write-Host "[依赖] 缺少 Pillow（流程图渲染必需），正在安装到流程专家私有Python环境..."
    & $runPy @runExtra -m pip install --upgrade --disable-pip-version-check "Pillow>=9.0"
    if (-not (Invoke-PythonCheck -exe $runPy -extra $runExtra -code "import PIL")) {
        Write-Host "[DEPENDENCY_MISSING] Pillow 自动安装失败。请检查网络后重跑，或手动执行："
        Write-Host "  & '$runPy' $($runExtra -join ' ') -m pip install --upgrade Pillow"
        exit 3
    }
}
Write-Host "[依赖] Pillow 可用；流程专家使用私有Python环境：$runPy"

$TempRoot = $null
$ZipPath = $null
try {
    if ($env:FLOW_EXPERT_LOCAL_PACKAGE) {
        $local = $env:FLOW_EXPERT_LOCAL_PACKAGE
        if (-not (Test-Path -LiteralPath $local)) { throw "本地测试包不存在：$local" }
        $localItem = Get-Item -LiteralPath $local
        if ($localItem.PSIsContainer) {
            throw "FLOW_EXPERT_LOCAL_PACKAGE需为release zip；本地runtime目录请直接调用 onboard.py --package <runtime目录>。"
        }
        $ZipPath = $localItem.FullName
    } else {
        if (-not $Tag) {
            if ($Version -ne "latest") { $Tag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" } }
        }
        if (-not $Tag -and $ExpectedSha256) { throw "固定校验发行版缺少tag，拒绝下载。" }
        $pinnedAssetName = if ($ExpectedSha256) { "flow-expert-$Version.zip" } else { "" }
        if ($ExpectedSha256 -notmatch '^[0-9a-f]{64}$') {
            if ($ExpectedSha256) { throw "固定SHA256格式无效，拒绝下载。" }
        }
        if ($Version -eq "latest" -and -not $Tag) {
            $apiUrl = "https://api.github.com/repos/$Repo/releases/latest"
            Write-Host "[下载] 解析GitHub最新Release：$Repo"
        } else {
            $apiUrl = "https://api.github.com/repos/$Repo/releases/tags/$Tag"
            Write-Host "[下载] 解析GitHub Release：$Tag"
        }
        $headers = @{ "User-Agent" = "flow-expert-install"; "Accept" = "application/vnd.github+json" }
        $release = Invoke-ApiWithRetry $apiUrl $headers
        $TempRoot = Join-Path ([IO.Path]::GetTempPath()) ("flow-expert-install-" + [guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Force -Path $TempRoot | Out-Null
        $zipAsset = $null
        foreach ($a in $release.assets) {
            if ($pinnedAssetName) {
                if ($a.name -eq $pinnedAssetName) { $zipAsset = $a; break }
            } elseif ($a.name -like "flow-expert-*.zip") { $zipAsset = $a; break }
        }
        if (-not $zipAsset) { throw "GitHub Release中未找到预期的flow-expert zip资产。" }
        $sha = ""
        if ($ExpectedSha256) {
            # The expected digest is embedded in the rendered installer.  The
            # release's own digest/checksum is untrusted metadata and may only
            # be used for an additional mismatch check.
            $sha = $ExpectedSha256.ToLowerInvariant()
            if ($zipAsset.digest -and $zipAsset.digest.ToLowerInvariant().StartsWith("sha256:")) {
                if ($zipAsset.digest.Substring(7).ToLowerInvariant() -ne $sha) {
                    throw "GitHub资产digest与已审核固定SHA256不一致，拒绝下载。"
                }
            }
        } else {
            if ($zipAsset.digest -and $zipAsset.digest.ToLowerInvariant().StartsWith("sha256:")) {
                $sha = $zipAsset.digest.Substring(7).ToLowerInvariant()
            }
            if (-not $sha) {
                $sumsAsset = $release.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" } | Select-Object -First 1
                if ($sumsAsset) {
                    $sumsTmp = Join-Path $TempRoot "SHA256SUMS.txt"
                    Invoke-DownloadWithRetry $sumsAsset.browser_download_url $sumsTmp
                    $sumsText = Get-Content -LiteralPath $sumsTmp -Raw -Encoding UTF8
                    foreach ($line in ($sumsText -split "`r?`n")) {
                        $parts = ($line.Trim() -split "\s+")
                        if ($parts.Length -ge 2 -and $parts[1].TrimStart("*") -eq $zipAsset.name) { $sha = $parts[0].ToLowerInvariant(); break }
                    }
                }
            }
        }
        if (-not $sha) { throw "Release缺少SHA256（资产digest或SHA256SUMS.txt），拒绝下载未校验的包。" }
        $ZipPath = Join-Path $TempRoot $zipAsset.name
        Write-Host "[下载] $($zipAsset.browser_download_url)"
        Invoke-DownloadWithRetry $zipAsset.browser_download_url $ZipPath
        $actual = (Get-FileHash -LiteralPath $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $sha) { throw "SHA256不匹配：expected=$sha actual=$actual" }
        Write-Host "[校验] SHA256通过：$actual"
        if ($PinnedArtifactManifestName) {
            # R3: onboard validates this sibling against the ZIP bytes,
            # embedded release.json and runtime identity.  Fetch it from the
            # approved Release and pin its digest; never accept only an
            # API-supplied digest as the expected value.
            $manifestAsset = $release.assets | Where-Object { $_.name -eq $PinnedArtifactManifestName } | Select-Object -First 1
            if (-not $manifestAsset) { throw "释放资产缺少固定制品清单：$PinnedArtifactManifestName，拒绝安装。" }
            if ($manifestAsset.digest -and $manifestAsset.digest.ToLowerInvariant().StartsWith("sha256:")) {
                if ($manifestAsset.digest.Substring(7).ToLowerInvariant() -ne $PinnedArtifactManifestSha256) {
                    throw "GitHub清单digest与已审核固定SHA256不一致，拒绝安装。"
                }
            }
            $manifestPath = Join-Path $TempRoot $PinnedArtifactManifestName
            Invoke-DownloadWithRetry $manifestAsset.browser_download_url $manifestPath
            $actualManifest = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($actualManifest -ne $PinnedArtifactManifestSha256) {
                throw "制品清单SHA256不匹配：expected=$PinnedArtifactManifestSha256 actual=$actualManifest"
            }
            Write-Host "[校验] 制品清单SHA256通过：$actualManifest"
        }
    }
    $ExtractDir = Join-Path ([IO.Path]::GetTempPath()) ("flow-expert-extract-" + [guid]::NewGuid().ToString("N"))
    Expand-Archive -LiteralPath $ZipPath -DestinationPath $ExtractDir -Force
    $entry = Join-Path $ExtractDir "deploy\onboard.py"
    if (-not (Test-Path -LiteralPath $entry)) { throw "发行包缺少deploy/onboard.py，拒绝绕过统一引导入口。" }
    $onboardArgs = @("-B", $entry, "--target", $Target, "--package", $ZipPath)
    if ($NoWait -or $env:FLOW_EXPERT_NO_WAIT -eq "1") { $onboardArgs += "--no-wait" }
    & $runPy @runExtra @onboardArgs
    $rc = $LASTEXITCODE
    Remove-Item -LiteralPath $ExtractDir -Recurse -Force -ErrorAction SilentlyContinue
    exit $rc
} finally {
    if ($TempRoot) { Remove-Item -LiteralPath $TempRoot -Recurse -Force -ErrorAction SilentlyContinue }
}
