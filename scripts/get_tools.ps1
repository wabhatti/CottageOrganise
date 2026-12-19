<#
  Downloads ExifTool, FFmpeg (ffmpeg/ffprobe), Czkawka CLI and the YuNet face-detection model into <project>\tools\.
  Windows PowerShell 5.1 compatible. Idempotent: skips tools already present unless -Force.
  Usage: powershell -ExecutionPolicy Bypass -File scripts\get_tools.ps1 [-Force]
#>
param([switch]$Force)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is far faster without the progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Root  = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Tools = Join-Path $Root 'tools'
$Tmp   = Join-Path $env:TEMP ('co_tools_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $Tools, $Tmp | Out-Null
$VersionsFile = Join-Path $Tools 'VERSIONS.txt'
$Versions = @{}
if (Test-Path $VersionsFile) {
    foreach ($line in Get-Content $VersionsFile) {
        if ($line -match '^\[(\w+)\]') { $cur = $Matches[1]; $Versions[$cur] = @() }
        elseif ($cur -and $line.Trim()) { $Versions[$cur] += $line }
    }
}

function Say($m) { Write-Host ("[get_tools] " + $m) }

function Get-Web($url, $out) {
    Say "downloading $url"
    Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing -Headers @{ 'User-Agent' = 'CottageOrganizer-get_tools' }
    Say ("  saved {0:N1} MB" -f ((Get-Item $out).Length / 1MB))
}
function Get-Text($url) {
    (Invoke-WebRequest -Uri $url -UseBasicParsing -Headers @{ 'User-Agent' = 'CottageOrganizer-get_tools' }).Content
}
function Sha256($p) { (Get-FileHash -Algorithm SHA256 -Path $p).Hash.ToLower() }
function Assert-Sha($actual, $expected, $what) {
    if ($actual -ne $expected.ToLower()) { throw "CHECKSUM MISMATCH for $what`n expected $expected`n actual   $actual" }
    Say "  sha256 verified for $what"
}

try {
    # ---------------- ExifTool ----------------
    $exif = Join-Path $Tools 'exiftool\exiftool.exe'
    if ((Test-Path $exif) -and -not $Force) { Say "exiftool present - skipping" }
    else {
        $ver = (Get-Text 'https://exiftool.org/ver.txt').Trim()
        $zipName = "exiftool-${ver}_64.zip"
        # exiftool.org links its Windows zip to SourceForge (official distribution); sha256 is checked against exiftool.org/checksums.txt
        $url = "https://sourceforge.net/projects/exiftool/files/$zipName/download"
        $zip = Join-Path $Tmp $zipName
        Get-Web $url $zip
        $sum = Sha256 $zip
        $cks = Get-Text 'https://exiftool.org/checksums.txt'
        $m = [regex]::Match($cks, "SHA2-256\(" + [regex]::Escape($zipName) + "\)\s*=\s*([0-9a-fA-F]{64})")
        if ($m.Success) { Assert-Sha $sum $m.Groups[1].Value $zipName }
        else { Say "  WARNING: $zipName not listed in checksums.txt; computed sha256 recorded only" }
        $x = Join-Path $Tmp 'exif_x'
        Expand-Archive -Path $zip -DestinationPath $x -Force
        $dest = Join-Path $Tools 'exiftool'
        if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        $inner = Get-ChildItem $x -Recurse -Filter 'exiftool(-k).exe' | Select-Object -First 1
        if (-not $inner) { throw 'exiftool(-k).exe not found in zip' }
        Copy-Item $inner.FullName (Join-Path $dest 'exiftool.exe')
        $files = Join-Path $inner.DirectoryName 'exiftool_files'
        if (-not (Test-Path $files)) { throw 'exiftool_files folder not found in zip' }
        Copy-Item $files (Join-Path $dest 'exiftool_files') -Recurse
        $Versions['exiftool'] = @("version $ver", "source $url", "sha256 $sum")
    }

    # ---------------- FFmpeg ----------------
    $ffp = Join-Path $Tools 'ffmpeg\ffprobe.exe'
    $ffm = Join-Path $Tools 'ffmpeg\ffmpeg.exe'
    if ((Test-Path $ffp) -and (Test-Path $ffm) -and -not $Force) { Say "ffmpeg present - skipping" }
    else {
        $url = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
        $zip = Join-Path $Tmp 'ffmpeg.zip'
        Get-Web $url $zip
        $sum = Sha256 $zip
        $expected = (Get-Text "$url.sha256").Trim().Split()[0]
        Assert-Sha $sum $expected 'ffmpeg-release-essentials.zip'
        $x = Join-Path $Tmp 'ff_x'
        Expand-Archive -Path $zip -DestinationPath $x -Force
        $dest = Join-Path $Tools 'ffmpeg'
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        foreach ($n in 'ffmpeg.exe', 'ffprobe.exe') {
            $f = Get-ChildItem $x -Recurse -Filter $n | Where-Object { $_.DirectoryName -like '*\bin' } | Select-Object -First 1
            if (-not $f) { throw "$n not found in zip" }
            Copy-Item $f.FullName (Join-Path $dest $n) -Force
        }
        $bn = (Get-ChildItem $x -Directory | Select-Object -First 1).Name
        $Versions['ffmpeg'] = @("version $bn", "source $url", "sha256 $sum")
    }

    # ---------------- Czkawka CLI ----------------
    $cz = Join-Path $Tools 'czkawka\czkawka_cli.exe'
    if ((Test-Path $cz) -and -not $Force) { Say "czkawka present - skipping" }
    else {
        $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/qarmin/czkawka/releases/latest' -Headers @{ 'User-Agent' = 'CottageOrganizer-get_tools' }
        $asset = $rel.assets | Where-Object { $_.name -match 'windows' -and $_.name -match 'czkawka_cli' -and $_.name -notmatch 'gui' } | Select-Object -First 1
        if (-not $asset) { throw 'no windows czkawka_cli asset in latest release' }
        Say ("czkawka release {0}, asset {1}" -f $rel.tag_name, $asset.name)
        $dl = Join-Path $Tmp $asset.name
        Get-Web $asset.browser_download_url $dl
        $sum = Sha256 $dl
        # GitHub exposes a per-asset digest ("sha256:...") for newer releases; verify when present.
        if ($asset.PSObject.Properties['digest'] -and $asset.digest -match '^sha256:([0-9a-fA-F]{64})$') {
            Assert-Sha $sum $Matches[1] $asset.name
        } else { Say "  no published digest for czkawka asset; computed sha256 recorded only" }
        $dest = Join-Path $Tools 'czkawka'
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        if ($asset.name -like '*.zip') {
            $x = Join-Path $Tmp 'cz_x'
            Expand-Archive -Path $dl -DestinationPath $x -Force
            $f = Get-ChildItem $x -Recurse -Filter '*.exe' | Select-Object -First 1
            Copy-Item $f.FullName $cz -Force
        } else { Copy-Item $dl $cz -Force }
        $Versions['czkawka'] = @("version $($rel.tag_name)", "source $($asset.browser_download_url)", "sha256 $sum")
    }

    # ---------------- YuNet face-detection model (OpenCV Zoo; used by junk triage) ----------------
    # Official repository github.com/opencv/opencv_zoo, models/face_detection_yunet (MIT licence).
    $yn = Join-Path $Tools 'models\face_detection_yunet_2023mar.onnx'
    $ynSha = '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4'
    if ((Test-Path $yn) -and -not $Force) { Say "yunet model present - skipping" }
    else {
        $url = 'https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx'
        $dl = Join-Path $Tmp 'yunet.onnx'
        Get-Web $url $dl
        $sum = Sha256 $dl
        Assert-Sha $sum $ynSha 'face_detection_yunet_2023mar.onnx'
        New-Item -ItemType Directory -Force -Path (Split-Path $yn) | Out-Null
        Copy-Item $dl $yn -Force
        $Versions['yunet'] = @("version face_detection_yunet_2023mar", "source $url", "sha256 $sum")
    }

    # ---------------- VERSIONS.txt ----------------
    $out = @()
    foreach ($k in 'exiftool', 'ffmpeg', 'czkawka', 'yunet') {
        if ($Versions.ContainsKey($k)) { $out += "[$k]"; $out += $Versions[$k]; $out += '' }
    }
    Set-Content -Path $VersionsFile -Value $out -Encoding UTF8
    Say "wrote $VersionsFile"
    Say 'done.'
}
finally {
    if (Test-Path $Tmp) { Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue }
}
