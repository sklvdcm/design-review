$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Не найден .venv\Scripts\python.exe. Создайте окружение и установите зависимости по README.md.'
}

function Test-PortAvailable([int]$Port) {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    try {
        $listener.Start()
        return $true
    }
    catch [System.Net.Sockets.SocketException] {
        return $false
    }
    finally {
        $listener.Stop()
    }
}

$port = 8765..8799 | Where-Object { Test-PortAvailable $_ } | Select-Object -First 1
if ($null -eq $port) {
    throw 'Нет свободного порта для локального запуска (8765–8799).'
}

$env:PORT = [string]$port
$env:PYTHONPYCACHEPREFIX = Join-Path $env:TEMP 'autoreview-pycache'
$url = "http://127.0.0.1:$port/"
Write-Host "Запускаю Авто дизайн ревью: $url"

$server = Start-Process -FilePath $python -ArgumentList 'server.py' -WorkingDirectory $PSScriptRoot -NoNewWindow -PassThru
try {
    $ready = $false
    for ($attempt = 0; $attempt -lt 50; $attempt++) {
        if ($server.HasExited) {
            throw "Сервер завершился с кодом $($server.ExitCode)."
        }
        $client = [System.Net.Sockets.TcpClient]::new()
        try {
            $client.Connect('127.0.0.1', $port)
            $ready = $true
            break
        }
        catch [System.Net.Sockets.SocketException] {
            Start-Sleep -Milliseconds 100
        }
        finally {
            $client.Dispose()
        }
    }
    if (-not $ready) {
        throw "Сервер не открыл порт $port за 5 секунд."
    }
    Start-Process $url
    $server.WaitForExit()
    $exitCode = $server.ExitCode
}
finally {
    if (-not $server.HasExited) {
        Stop-Process -Id $server.Id -Force
    }
}
exit $exitCode
