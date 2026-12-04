# Builds dist\CopyDeck.exe (single file, no console window).
# Needs: pip install -r requirements.txt
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python tools\make_icon.py
# Build into a staging folder first: the exe in dist\ is locked while the app
# is running, and PyInstaller would fail half-way trying to replace it.
python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name CopyDeck --icon assets\icon.ico `
    --add-data "copydeck\ui;copydeck\ui" `
    --collect-all MetaTrader5 --collect-all numpy `
    --distpath build\out `
    run.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit code $LASTEXITCODE)" }
New-Item -ItemType Directory -Force dist | Out-Null
try {
    Copy-Item build\out\CopyDeck.exe dist\CopyDeck.exe -Force
    Write-Output "Built: $PSScriptRoot\dist\CopyDeck.exe"
} catch {
    Copy-Item build\out\CopyDeck.exe dist\CopyDeck.new.exe -Force
    Write-Output "CopyDeck.exe is in use (close the app to replace it)."
    Write-Output "Built: $PSScriptRoot\dist\CopyDeck.new.exe"
}
