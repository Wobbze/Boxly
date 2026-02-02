Set-Location -Path $PSScriptRoot

# Activate venv
& .\.venv\Scripts\Activate.ps1

# Start Boxly
python .\app.py
