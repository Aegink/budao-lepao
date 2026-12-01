$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# Pinned Windows x64 runtime from Astral's 20261026 public release.
$archiveUrl = 'https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.12.16%2B20261026-x86_64-pc-windows-msvc-install_only_stripped.tar.gz'
$archiveSha256 = '1f2ab53880fc67ea323398c6388e05af28addc99a8e389209f08a51fdff4b149'
$projectDir = Split-Path -Parent $PSScriptRoot
$cacheDir = [IO.Path]::GetFullPath((Join-Path $projectDir '.python-runtime'))
$runtimeDir = Join-Path $cacheDir 'cpython-3.12-win-amd64'
$runtimePython = Join-Path $runtimeDir 'python.exe'
$workDir = $null

function Test-Runtime([string]$Path) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    try {
        & $Path -I -c "import ensurepip, ssl, struct, sys, venv; sys.exit(0 if sys.version_info[:2] == (3, 12) and struct.calcsize('P') == 8 else 1)" *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Get-ArchiveSha256([string]$Path) {
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try {
            return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-', '')
        } finally {
            $stream.Dispose()
        }
    } finally {
        $algorithm.Dispose()
    }
}

try {
    if (Test-Runtime $runtimePython) { exit 0 }
    if (Test-Path -LiteralPath $runtimeDir) {
        throw 'An incomplete project Python exists. Rename .python-runtime and retry, or specify an existing Python 3.12 executable.'
    }
    $architecture = $env:PROCESSOR_ARCHITEW6432
    if (!$architecture) { $architecture = $env:PROCESSOR_ARCHITECTURE }
    if ($architecture -ne 'AMD64') {
        throw 'Automatic Python download requires x64 Windows. Specify a compatible Python 3.12 executable manually.'
    }
    $tar = Join-Path $env:SystemRoot 'System32\tar.exe'
    if (!(Test-Path -LiteralPath $tar -PathType Leaf)) {
        throw 'Windows tar.exe is unavailable. Install 64-bit Python 3.12 manually and retry.'
    }

    [void][IO.Directory]::CreateDirectory($cacheDir)
    $workDir = Join-Path $cacheDir ('.bootstrap-' + [guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($workDir)
    $archivePath = Join-Path $workDir 'python.tar.gz'
    Write-Host 'Downloading CPython 3.12.16 x64 from Astral (GitHub)...'
    try {
        Invoke-WebRequest -UseBasicParsing -Uri $archiveUrl -OutFile $archivePath -TimeoutSec 120
    } catch {
        throw "Python download failed. Check access to GitHub and its release assets. $($_.Exception.Message)"
    }
    if ((Get-ArchiveSha256 $archivePath) -ne $archiveSha256) {
        throw 'Python download failed SHA-256 verification.'
    }

    Write-Host 'Download verified. Extracting Python into the project...'
    & $tar -xzf $archivePath -C $workDir
    if ($LASTEXITCODE -ne 0) { throw 'Python archive extraction failed.' }
    $extractedRuntime = Join-Path $workDir 'python'
    if (!(Test-Runtime (Join-Path $extractedRuntime 'python.exe'))) {
        throw 'The extracted interpreter failed the Python 3.12 and venv checks.'
    }
    try {
        [IO.Directory]::Move($extractedRuntime, $runtimeDir)
    } catch {
        # A simultaneous installer can have published the same healthy runtime.
        if (!(Test-Runtime $runtimePython)) { throw }
    }
    Write-Host 'Project-local Python is ready.'
} catch {
    [Console]::Error.WriteLine("ERROR: $($_.Exception.Message)")
    exit 1
} finally {
    if ($workDir -and (Split-Path -Parent ([IO.Path]::GetFullPath($workDir))) -eq $cacheDir) {
        Remove-Item -LiteralPath $workDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
