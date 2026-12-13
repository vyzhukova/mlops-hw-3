$ErrorActionPreference = 'Stop'

python -c "import psycopg" 2>$null
if ($LASTEXITCODE -ne 0) { throw 'The one-time migration needs psycopg. Install project dependencies with: python -m pip install -r requirements.txt' }

$compose = Join-Path $PSScriptRoot 'compose.yaml'
$env:NIMBUS_DATABASE_URL = 'postgresql://nimbus:nimbus-local@127.0.0.1:15432/nimbus'
$env:SERVICE_API_URL = 'http://127.0.0.1:8100'
if (-not $env:SERVICE_API_TOKEN) { $env:SERVICE_API_TOKEN = 'nimbus-local-service-token' }

docker compose -f $compose -p mlops-hw-3 up -d --build --wait postgres domain-api
if ($LASTEXITCODE -ne 0) { throw 'Could not start PostgreSQL and the domain API.' }

$migrationScript = Join-Path $PSScriptRoot 'tools\migrate_sqlite_to_postgres.py'
# Exit code 10 means a pending migration needs exclusive access to the data.
python $migrationScript
if ($LASTEXITCODE -eq 10) {
    Write-Host 'Stopping the NimbusDesk app for the pending migration.'
    docker compose -f $compose -p mlops-hw-3 stop app
    if ($LASTEXITCODE -ne 0) { throw 'Could not stop the NimbusDesk app container.' }
    python $migrationScript
}
if ($LASTEXITCODE -eq 10) { throw 'Port 8000 still responds after stopping the NimbusDesk app container. Stop the other app using port 8000 and retry.' }
if ($LASTEXITCODE -ne 0) { throw 'Could not migrate existing application state into PostgreSQL.' }

docker compose -f $compose -p mlops-hw-3 up -d --build
if ($LASTEXITCODE -ne 0) { throw 'Could not start the full NimbusDesk Compose environment.' }

$ready = $false
$lastError = 'Readiness endpoints have not responded.'
Write-Host 'Waiting for the NimbusDesk API and trace viewer. The app builds its indexes before opening port 8000.'
for ($n = 0; $n -lt 300; $n++) {
    Start-Sleep -Seconds 2
    try {
        $health = Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 3
        $viewer = Invoke-WebRequest 'http://127.0.0.1:8090/health' -UseBasicParsing -TimeoutSec 3
        if ($health.app -eq 'ok' -and $health.domain_service.available -and $viewer.StatusCode -eq 200) { $ready = $true; break }
        $lastError = "API status: $($health.app), domain API ready: $($health.domain_service.available), trace viewer HTTP: $($viewer.StatusCode)."
    } catch {
        $lastError = $_.Exception.Message
    }
    if (($n + 1) % 10 -eq 0) { Write-Host "Still waiting. Last readiness check: $lastError" }
}
if (-not $ready) { throw "The app did not become healthy. Last readiness check: $lastError. Inspect container logs with: docker compose -f compose.yaml -p mlops-hw-3 logs app trace-viewer model-init" }

Write-Host 'NimbusDesk is ready: http://localhost:8000'
Write-Host 'Trace viewer: http://localhost:8090'
Write-Host 'Stop the stack with: docker compose -f compose.yaml -p mlops-hw-3 down'
