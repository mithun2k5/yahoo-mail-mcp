# Yahoo Mail MCP - installer for Windows 10 and 11.
# Run it from this folder:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
# No administrator rights needed.
param(
    [string]$Email = "",
    [switch]$SkipLoginTest,     # do not connect to Yahoo
    [switch]$Uninstall
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$venvPy = Join-Path $PSScriptRoot "venv\Scripts\python.exe"

function Stop-Setup($msg) { Write-Host ""; Write-Host "STOP: $msg" -ForegroundColor Red; exit 1 }

if ($Uninstall) {
    if (-not (Test-Path -LiteralPath $venvPy)) { Stop-Setup "nothing is installed in this folder" }
    & $venvPy windows_setup.py uninstall
    exit $LASTEXITCODE
}

Write-Host "==> Yahoo Mail MCP setup for Windows"

# 1. Python 3.10 or newer -------------------------------------------------
# "python" can be a Microsoft Store shortcut that is not Python, so each
# candidate has to run and report its version.
function Find-Python {
    $check = "import sys; print(sys.executable) if sys.version_info >= (3, 10) else sys.exit(1)"
    $try = @(@("py", "-3"), @("python"), @("python3"))
    foreach ($d in (Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue)) { $try += , @($d.FullName) }
    foreach ($c in $try) {
        if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($c | Select-Object -Skip 1)
        $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
        try { $out = & $c[0] @rest -c $check 2>$null } catch { $out = $null }
        $ok = ($LASTEXITCODE -eq 0); $ErrorActionPreference = $old
        if ($ok -and $out) { return ([string]($out | Select-Object -Last 1)).Trim() }
    }
    return $null
}
$py = Find-Python
if (-not $py) {
    Stop-Setup ("Python 3.10 or newer was not found. Install it with this command, open a NEW PowerShell window, then run setup.ps1 again:`n`n" +
                "    winget install -e --id Python.Python.3.13`n")
}
Write-Host "    using $py"

# 2. Private Python environment ------------------------------------------
Write-Host "==> Installing the MCP package (about a minute)"
if (Test-Path -LiteralPath (Join-Path $PSScriptRoot "venv")) {
    try { Remove-Item -LiteralPath (Join-Path $PSScriptRoot "venv") -Recurse -Force }
    catch { Stop-Setup "Claude Desktop is still using this folder. Exit it (near the clock, click ^, right-click the Claude icon, Exit) and run setup.ps1 again." }
}
& $py -m venv venv
if ($LASTEXITCODE -ne 0) { Stop-Setup "could not create the Python environment" }
& $venvPy -m pip install --quiet --disable-pip-version-check -r requirements.txt
if ($LASTEXITCODE -ne 0) { Stop-Setup "could not install the MCP package. Check your internet connection." }
Write-Host "    done"

# 3. Yahoo address and app password --------------------------------------
Write-Host "==> Yahoo account"
$known = ""
if (Test-Path -LiteralPath "config.json") {
    try { $known = [string](Get-Content -Raw -LiteralPath "config.json" | ConvertFrom-Json).email } catch { $known = "" }
}
$save = $true
if (-not $Email -and $known) {
    & $venvPy windows_setup.py has $known
    if ($LASTEXITCODE -eq 0) {
        $a = Read-Host "    A password for $known is already stored. Use it? [Y/n]"
        if ($a -notmatch "^[Nn]") { $save = $false }
    }
}
if ($save) {
    for ($i = 0; -not $Email -and $i -lt 5; $i++) {
        $Email = (Read-Host "    Type your Yahoo address, then press Enter").Trim()
        if ($Email -notmatch "^[^@\s]+@[^@\s]+$") {
            Write-Host "    That is not an email address. Example: name@yahoo.com" -ForegroundColor Yellow
            $Email = ""
        }
    }
    if ($Email -notmatch "^[^@\s]+@[^@\s]+$") { Stop-Setup "that is not an email address" }
    Write-Host ""
    Write-Host "    You need a Yahoo APP PASSWORD, not your normal password:"
    Write-Host "      https://login.yahoo.com/account/security"
    Write-Host "      External connections, then Create app password"
    Write-Host ""
    & $venvPy windows_setup.py save $Email
    if ($LASTEXITCODE -ne 0) { Stop-Setup "the password was not stored" }
}

# 4. Connection test ------------------------------------------------------
if (-not $SkipLoginTest) {
    Write-Host "==> Testing the Yahoo connection"
    & $venvPy windows_setup.py test
    if ($LASTEXITCODE -ne 0) { Stop-Setup "could not connect to Yahoo. Run setup.ps1 again to enter the password again." }
}

# 5. Claude Desktop -------------------------------------------------------
Write-Host "==> Adding the server to Claude Desktop"
# An open Claude Desktop can overwrite its settings file, so it has to be closed.
function Test-ClaudeOpen {
    [bool](Get-Process -Name "claude" -ErrorAction SilentlyContinue | Where-Object { $_.Path -match "\\WindowsApps\\Claude_|\\AnthropicClaude\\" })
}
while (Test-ClaudeOpen) {
    Read-Host "    Claude Desktop is open. Near the clock, click ^, right-click the Claude icon, choose Exit, then press Enter here" | Out-Null
}
& $venvPy windows_setup.py register
if ($LASTEXITCODE -ne 0) { Stop-Setup "Claude Desktop was not changed" }

Write-Host ""
Write-Host "DONE" -ForegroundColor Green
Write-Host "  Open Claude Desktop and ask: Check my Yahoo mail status"
exit 0
