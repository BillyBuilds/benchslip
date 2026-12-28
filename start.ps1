# Starts BenchSlip on Windows. The first run also installs the Python packages it needs.
#   .\start.ps1          your own workspace
#   .\start.ps1 -Demo    a made-up repair shop to look around in
# Add -NoBrowser to stop it opening a browser tab.
param([switch]$Demo, [int]$Port = 5050, [switch]$NoBrowser)

$ErrorActionPreference = "Stop"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$installed = Join-Path $PSScriptRoot ".venv\benchslip-installed.txt"
if (-not (Test-Path $installed)) {
    Write-Host "First run: installing the Python packages (about a minute)..."
    python -m venv (Join-Path $PSScriptRoot ".venv")
    if ($LASTEXITCODE -ne 0) { throw "Couldn't set up Python. Install Python 3.12 or newer and try again." }
    & $python -m pip install --quiet --disable-pip-version-check -r (Join-Path $PSScriptRoot "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "Couldn't install the packages. Check your internet and try again." }
    Set-Content -Path $installed -Value "ok"
}
$options = @("--port", $Port)
if ($Demo) { $options += "--demo" }
if ($NoBrowser) { $options += "--no-browser" }
& $python (Join-Path $PSScriptRoot "run.py") @options
