param([string]$Target = $(if ($env:FLOW_EXPERT_TARGET) { $env:FLOW_EXPERT_TARGET } else { "dsh" }))
$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$Target = $Target.Trim().ToLower()
if ($Target -notin @("dsh", "hermes", "doubao")) { throw "FLOW_EXPERT_TARGET must be dsh, hermes, or doubao" }
$version = "0.2.1-20261221-r9-fix1"
$asset = "dsh-flow-expert-$version-public.zip"
$sha256 = "17fb3884f51bd0ffeb453f0b2a3a367b3c6a2b96597f9da93ee9f36c357d3099"
$url = "https://github.com/Eagle-Yin/flow-expert/releases/download/v$version/$asset"
$work = Join-Path $env:TEMP ("flow-expert-install-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $work | Out-Null
$zip = Join-Path $work $asset
Write-Host "[FLOW_EXPERT] downloading $url"
Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
$actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actual -ne $sha256) { throw "SHA256 mismatch: expected $sha256, actual $actual" }
Write-Host "[FLOW_EXPERT] package SHA256 verified: $actual"
Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $work "pkg") -Force
$pkg = Join-Path $work "pkg"
$entry = Join-Path $pkg "deploy\install_$Target.ps1"
if (-not (Test-Path $entry)) { throw "installer target script missing: $entry" }
$prefix = switch ($Target) {
  "dsh" { Join-Path $HOME ".flow-expert\dsh" }
  "hermes" { Join-Path $HOME ".flow-expert\hermes" }
  "doubao" { Join-Path $HOME ".flow-expert\doubao" }
}
& powershell -NoProfile -ExecutionPolicy Bypass -File $entry -Package $zip -Prefix $prefix -NoOpenDownload
if ($LASTEXITCODE -ne 0) { throw "flow-expert installation failed with exit $LASTEXITCODE" }
Write-Host "[FLOW_EXPERT_OK] target=$Target prefix=$prefix"
Write-Host "DSH: reload or new session when prompted; Hermes/Doubao: follow installer output. No manual file editing is required."
