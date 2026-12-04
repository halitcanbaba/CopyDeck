# Builds dist\CopyDeck.exe (single file, no console window).
# Needs: pip install pyinstaller pywebview psutil MetaTrader5
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python tools\make_icon.py
python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name CopyDeck --icon assets\icon.ico `
    --add-data "copydeck\ui;copydeck\ui" `
    --collect-all MetaTrader5 --collect-all numpy `
    run.py
Write-Output "Hazir: $PSScriptRoot\dist\CopyDeck.exe"
