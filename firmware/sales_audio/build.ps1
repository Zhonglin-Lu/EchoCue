param([string]$FlashPort)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$build = Join-Path $repo 'build/sales-audio'

if (-not (Get-Command idf.py -ErrorAction SilentlyContinue)) {
    $toolchain = Join-Path $repo '../.toolchain'
    $export = Join-Path $toolchain 'esp-idf-v5.5.3/export.ps1'
    if (-not (Test-Path -LiteralPath $export)) {
        throw 'Activate ESP-IDF 5.5.3 in this PowerShell session.'
    }
    $env:IDF_TOOLS_PATH = (Resolve-Path (Join-Path $toolchain 'tools')).Path
    . $export
}

function Assert-Succeeded([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed (exit $LASTEXITCODE)." }
}

$version = idf.py --version
Assert-Succeeded 'ESP-IDF detection'
if ($version -notmatch 'ESP-IDF v5\.5\.3(?:$|[-+])') {
    throw "ESP-IDF 5.5.3 is required. Found $version."
}
$cached = if (Test-Path (Join-Path $repo 'managed_components/espressif__esp_codec_dev')) { 'ON' } else { 'OFF' }
$idfArgs = @('-C', $PSScriptRoot, '-B', $build, '-D', "SDKCONFIG=$build/sdkconfig",
             '-D', "SDKCONFIG_DEFAULTS=$PSScriptRoot/sdkconfig.defaults", '-D', 'IDF_TARGET=esp32c3',
             '-D', "PASSPORT_AUDIO_USE_CACHED_COMPONENTS=$cached")
idf.py @idfArgs build
Assert-Succeeded 'Firmware build'
$merged = Join-Path $build 'FoloToy-AI-Passport-full.bin'
idf.py @idfArgs merge-bin -o $merged
Assert-Succeeded 'Firmware merge'
python (Join-Path $repo 'tools/verify_firmware.py') $build
Assert-Succeeded 'Firmware verification'
python (Join-Path $repo 'tools/archive_firmware.py') create $build --archive-root (Join-Path $build 'firmware')
Assert-Succeeded 'Firmware archive'

$app = Join-Path $build 'FoloToy-AI-Passport.bin'
Get-FileHash -LiteralPath $app -Algorithm SHA256 | Format-List

if ($FlashPort) {
    $deviceTable = Join-Path $build 'device-partition-table.bin'
    python -m esptool --chip esp32c3 --port $FlashPort --baud 460800 read_flash 0x8000 0x1000 $deviceTable
    Assert-Succeeded 'Reading the existing partition table'
    python (Join-Path $PSScriptRoot 'check_flash.py') $build $deviceTable
    Assert-Succeeded 'Device partition compatibility'
    python -m esptool --chip esp32c3 --port $FlashPort --baud 460800 write_flash 0x10000 $app
    Assert-Succeeded 'Application flash'
}
