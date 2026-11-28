# Developer-only build. Release users run the checked-in classes.dex without Java/SDK.
$ErrorActionPreference = 'Stop'
$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$sdkRoot = $env:ANDROID_HOME
if (-not $sdkRoot) { $sdkRoot = $env:ANDROID_SDK_ROOT }
if (-not $sdkRoot) { $sdkRoot = Join-Path $env:LOCALAPPDATA 'Programs\AndroidSDK' }
if (-not (Test-Path -LiteralPath $sdkRoot)) { throw 'Android SDK not found; set ANDROID_HOME.' }

$javacPath = if ($env:JAVA_HOME) { Join-Path $env:JAVA_HOME 'bin\javac.exe' } else { (Get-Command javac.exe).Source }
$platform = Get-ChildItem -LiteralPath (Join-Path $sdkRoot 'platforms') -Directory |
    Where-Object Name -Match '^android-\d+$' | Sort-Object { [int]($_.Name -replace 'android-', '') } -Descending |
    Select-Object -First 1
if (-not $platform) { throw 'Install an Android SDK platform (API 31 or later).' }
$androidJar = Join-Path $platform.FullName 'android.jar'
$buildTools = Get-ChildItem -LiteralPath (Join-Path $sdkRoot 'build-tools') -Directory |
    Where-Object Name -Match '^\d+\.\d+\.\d+$' | Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1
if (-not $buildTools) { throw 'Android SDK build-tools not found.' }
$d8 = Join-Path $buildTools.FullName 'd8.bat'
$source = Join-Path $projectRoot 'tools\android_sensor_helper\SensorInjectionHelper.java'
$scratch = Join-Path $projectRoot ('.webui\sensor-helper-build\' + [guid]::NewGuid().ToString('N'))
$classes = Join-Path $scratch 'classes'
$output = Join-Path $projectRoot 'lepao\android_sensor'
New-Item -ItemType Directory -Force -Path $classes, $output | Out-Null
& $javacPath --release 8 -encoding UTF-8 -classpath $androidJar -d $classes $source
if ($LASTEXITCODE -ne 0) { throw 'javac failed.' }
$classFiles = @(Get-ChildItem -LiteralPath $classes -Filter '*.class' -Recurse -File | Sort-Object FullName | ForEach-Object FullName)
& $d8 --release --min-api 31 --lib $androidJar --output $output @classFiles
if ($LASTEXITCODE -ne 0) { throw 'd8 failed.' }
$manifest = [ordered]@{
    protocol = 1
    class = 'SensorInjectionHelper'
    min_sdk = 31
    sample_hz = 50
    sha256 = (Get-FileHash -LiteralPath (Join-Path $output 'classes.dex') -Algorithm SHA256).Hash.ToLowerInvariant()
    source_sha256 = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant()
}
$json = ($manifest | ConvertTo-Json) + "`n"
[System.IO.File]::WriteAllText((Join-Path $output 'manifest.json'), $json, [System.Text.UTF8Encoding]::new($false))
Write-Output ('Built ' + (Join-Path $output 'classes.dex'))
Write-Output ('SHA256 ' + $manifest.sha256)
