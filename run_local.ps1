$ErrorActionPreference = 'Stop'

$taskRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$modelPath = Join-Path $taskRoot 'work\ollama-models'
$ollamaExe = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
if (-not (Test-Path -LiteralPath $ollamaExe)) { $ollamaExe = Join-Path $env:USERPROFILE 'AppData\Local\Programs\Ollama\ollama.exe' }
if (-not (Test-Path -LiteralPath $ollamaExe)) {
    $ollamaCommand = Get-Command ollama -ErrorAction SilentlyContinue
    if ($ollamaCommand) { $ollamaExe = $ollamaCommand.Source }
}
if (-not (Test-Path -LiteralPath $ollamaExe)) { throw 'Ollama is not installed. Install it from https://ollama.com/download/windows.' }

$env:OLLAMA_MODELS = $modelPath
$env:OLLAMA_HOST = '127.0.0.1:11434'
$env:LLM_PROVIDER = 'ollama'
$env:OLLAMA_MODEL = 'qwen3.5:4b'
$env:OLLAMA_EMBED_MODEL = 'nomic-embed-text'
$env:OLLAMA_BASE_URL = 'http://127.0.0.1:11434'
$env:QDRANT_URL = 'http://127.0.0.1:6333'
$env:RAG_BACKEND = 'qdrant'

$ready = $false
try { Invoke-RestMethod 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null; $ready = $true } catch {}
if (-not $ready) {
    Start-Process -FilePath $ollamaExe -ArgumentList 'serve' -WindowStyle Hidden
    for ($n = 0; $n -lt 30; $n++) {
        Start-Sleep -Seconds 1
        try { Invoke-RestMethod 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null; $ready = $true; break } catch {}
    }
}
if (-not $ready) { throw 'Ollama server did not start at 127.0.0.1:11434.' }

$installedModels = & $ollamaExe list | Out-String
if ($installedModels -notmatch '(?m)^nomic-embed-text(?::|\s)') {
    Write-Host 'Downloading the local embedding model...'
    & $ollamaExe pull nomic-embed-text
    if ($LASTEXITCODE -ne 0) { throw 'Could not download nomic-embed-text.' }
}

docker compose -f (Join-Path $PSScriptRoot 'compose.yaml') -p mlops-hw-3 up -d qdrant
if ($LASTEXITCODE -ne 0) { throw 'Could not start the project Qdrant container.' }
python (Join-Path $PSScriptRoot 'tools\index_vectors.py')
if ($LASTEXITCODE -ne 0) { throw 'Could not index knowledge documents into Qdrant.' }
python (Join-Path $PSScriptRoot 'tools\rebuild_memory_index.py')
if ($LASTEXITCODE -ne 0) { throw 'Could not rebuild user memory vectors in Qdrant.' }

try {
    $existingApi = Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 2
    if ($existingApi.llm.provider -eq 'ollama' -and $existingApi.vector_store.provider -eq 'qdrant') {
        Write-Host 'The local model API is already running at http://localhost:8000.'
        exit 0
    }
    throw 'Port 8000 is already used by another app instance. Stop it before starting this version.'
} catch {
    if ($_.Exception.Message -match 'already used by another app instance') { throw }
}

Write-Host 'Using qwen3.5:4b locally. Press Ctrl+C to stop the app.'
python (Join-Path $PSScriptRoot 'app.py')
