# Tests and builds the APK: %LOCALAPPDATA%\MalamuteRemoteBuild\Malamute.apk
# The sources live in a Google Drive folder with a non-ASCII path, so they are copied to C: first.
param([string[]]$Tasks = @('testDebugUnitTest', 'assembleDebug'))
if (-not $env:JAVA_HOME) { $env:JAVA_HOME = "$HOME\android-tools\jdk17" }
if (-not $env:ANDROID_HOME) { $env:ANDROID_HOME = "$env:LOCALAPPDATA\Android\Sdk" }
$out = "$env:LOCALAPPDATA\MalamuteRemoteBuild"
$src = "$out\src"
robocopy $PSScriptRoot $src /MIR /XD build .gradle .kotlin /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "copying the sources failed ($LASTEXITCODE)" }
& "$src\gradlew.bat" -p $src @Tasks
if ($LASTEXITCODE) { exit $LASTEXITCODE }
$apk = "$src\app\build\outputs\apk\debug\app-debug.apk"
if ($Tasks -contains 'assembleDebug') { Copy-Item $apk "$out\Malamute.apk"; "APK: $out\Malamute.apk" }
exit 0
