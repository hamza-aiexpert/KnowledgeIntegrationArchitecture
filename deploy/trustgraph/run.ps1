# Start or stop the local TrustGraph used as an extraction engine (D63).
#
#   powershell -File deploy\trustgraph\run.ps1 up      # start (first start takes 1-3 minutes)
#   powershell -File deploy\trustgraph\run.ps1 down    # stop, keep its data
#   powershell -File deploy\trustgraph\run.ps1 purge   # stop and DELETE its data (all collections)
#   powershell -File deploy\trustgraph\run.ps1 token   # print the gateway token for OC_TRUSTGRAPH_TOKEN
#
# The OpenAI key is passed from OPENAI_API_KEY for this command only; it is never
# written to a file. Ports are bound to 127.0.0.1 (see prepare.py).
param([ValidateSet("up", "down", "purge", "token", "ps")][string]$Action = "up")
$ErrorActionPreference = "Stop"
$run = Join-Path $PSScriptRoot "run"
if (-not (Test-Path (Join-Path $run "docker-compose.yaml"))) {
    throw "deploy\trustgraph\run is missing: generate it first (see deploy\trustgraph\README.md)"
}
Push-Location $run
try {
    switch ($Action) {
        "up" {
            if (-not $env:OPENAI_API_KEY) { throw "OPENAI_API_KEY is not set" }
            $env:OPENAI_TOKEN = $env:OPENAI_API_KEY
            docker compose -p trustgraph up -d
        }
        "down" { $env:OPENAI_TOKEN = ""; docker compose -p trustgraph down }
        "purge" { $env:OPENAI_TOKEN = ""; docker compose -p trustgraph down -v }
        "ps" { $env:OPENAI_TOKEN = ""; docker compose -p trustgraph ps }
        "token" {
            (Get-Content .env | Where-Object { $_ -like "IAM_BOOTSTRAP_TOKEN=*" }) -replace "^IAM_BOOTSTRAP_TOKEN=", ""
        }
    }
} finally {
    Remove-Item Env:OPENAI_TOKEN -ErrorAction SilentlyContinue
    Pop-Location
}
