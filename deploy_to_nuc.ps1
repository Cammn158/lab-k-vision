param(
    [string]$NucUser = "aclab",
    [string]$NucHost = "aclab-1.tail700392.ts.net",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$remote = "${NucUser}@${NucHost}"
$archive = Join-Path $env:TEMP "lab-k-nuc-server.tar.gz"

if (Test-Path $archive) { Remove-Item $archive -Force }

Write-Host "==> [1/3] Packing nuc-server into ${archive}..."
$tarArgs = @(
    "-C", "D:\01_Workspace\lab-k-vision",
    "--exclude=nuc-server/.venv",
    "--exclude=nuc-server/data",
    "--exclude=nuc-server/models",
    "--exclude=__pycache__",
    "--exclude=*.pyc"
)
if ($SkipInstall) {
    $tarArgs += "--exclude=nuc-server/config.yaml"
}
$tarArgs += @("-czf", $archive, "nuc-server")
& tar.exe @tarArgs

if ($LASTEXITCODE -ne 0 -or -not (Test-Path $archive)) {
    throw "Failed to create archive $archive"
}
$sizeKb = [math]::Round((Get-Item $archive).Length / 1KB, 1)
Write-Host "    Archive ready: ${sizeKb} KB"

Write-Host "==> [2/3] Uploading archive to ${remote}:~/lab-k-nuc-server.tar.gz (enter SSH password)..."
scp $archive "${remote}:~/lab-k-nuc-server.tar.gz"
if ($LASTEXITCODE -ne 0) {
    throw "scp upload failed (exit $LASTEXITCODE)"
}

Remove-Item $archive -Force -ErrorAction SilentlyContinue

$remoteCmd = "mkdir -p ~/lab-k-vision && tar -xzf ~/lab-k-nuc-server.tar.gz -C ~/lab-k-vision && rm -f ~/lab-k-nuc-server.tar.gz && chmod +x ~/lab-k-vision/nuc-server/scripts/*.sh"
if ($SkipInstall) {
    $remoteCmd += " && systemctl --user restart lab-k-vision.service && sleep 2 && systemctl --user --no-pager status lab-k-vision.service | head -n 15"
} else {
    $remoteCmd += " && ~/lab-k-vision/nuc-server/scripts/install_on_nuc.sh"
}

Write-Host "==> [3/3] Extracting and installing on ${remote} (enter SSH password, then sudo password if prompted)..."
ssh -t $remote $remoteCmd
if ($LASTEXITCODE -ne 0) {
    throw "Remote extract/install failed (exit $LASTEXITCODE)"
}
