$ErrorActionPreference = 'Stop'

$Asset = 'melvor-mcp-windows-x64.exe'
if ($env:MELVOR_MCP_VERSION) {
    $Url = "https://github.com/ayberk/melvor-mcp/releases/download/$($env:MELVOR_MCP_VERSION)/$Asset"
} else {
    $Url = "https://github.com/ayberk/melvor-mcp/releases/latest/download/$Asset"
}

$InstallDir = if ($env:MELVOR_MCP_INSTALL_DIR) {
    $env:MELVOR_MCP_INSTALL_DIR
} else {
    Join-Path $env:LOCALAPPDATA 'melvor-mcp'
}
$Dest = Join-Path $InstallDir 'melvor-mcp.exe'
$Tmp = "$Dest.tmp.$PID"

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
try {
    Write-Host "Downloading $Asset from $Url..."
    Invoke-WebRequest -Uri $Url -OutFile $Tmp -UseBasicParsing
    Move-Item -Path $Tmp -Destination $Dest -Force
} finally {
    if (Test-Path $Tmp) {
        Remove-Item -Path $Tmp -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "Installed melvor-mcp to $Dest"
& $Dest --install @args
