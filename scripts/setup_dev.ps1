param(
    [Parameter(Mandatory = $true)]
    [string]$VenvPythonDir,
    [switch]$NoUv
)

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")

$PythonExe = $VenvPythonDir
if (Test-Path -LiteralPath $PythonExe -PathType Container) {
    $candidate = Join-Path $PythonExe "python.exe"
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
        $candidate = Join-Path $PythonExe "python"
    }
    $PythonExe = $candidate
}
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Venv Python not found: $VenvPythonDir (pass python.exe or its Scripts/bin directory)."
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path

$UvPath = (Get-Command uv -ErrorAction SilentlyContinue).Source
$UseUv = ([bool]$UvPath) -and (-not $NoUv)

Write-Host "Installing into $PythonExe..."
if ($UseUv) {
    Write-Host "Using uv pip for installs (-NoUv to use the venv's pip)."
} else {
    Write-Host "Using the venv's pip for installs."
}

$Targets = @(
    @{ Label = "pytest"; Args = @("pytest") }
    @{ Label = "pytest-cov"; Args = @("pytest-cov") }
    @{ Label = "pfa-ir-schema (leaf dependency, must go first)"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-ir-schema")) }
    @{ Label = "pfa-fx (leaf FX dependency)"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-fx")) }
    @{ Label = "pfa-ir-verifier"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-ir-verifier")) }
    @{ Label = "pfa-parser"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-parser")) }
    @{ Label = "pfa-ir-consolidator"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-ir-consolidator")) }
    @{ Label = "pfa-analysis"; Args = @("-e", (Join-Path $RepoRoot "packages/pfa-analysis")) }
    @{ Label = "pfa-cli"; Args = @("-e", (Join-Path $RepoRoot "apps/pfa-cli")) }
)

foreach ($Target in $Targets) {
    Write-Host "Installing $($Target.Label)..."
    $pkgArgs = $Target.Args
    if ($UseUv) {
        & $UvPath pip install --python $PythonExe @pkgArgs
    } else {
        & $PythonExe -m pip install @pkgArgs
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install $($Target.Label)."
    }
}

Write-Host ""
Write-Host "All packages installed into $PythonExe."
Write-Host "Activate the venv and run: pfa --help"
