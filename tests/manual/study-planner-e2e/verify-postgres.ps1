[CmdletBinding()]
param(
    [ValidateSet('Prepare', 'Scenario', 'PatchFixture')]
    [string]$Mode = 'Scenario',
    [string]$Python = '',
    [string]$EnvFile = '',
    [string]$Owner = 'manual-check',
    [switch]$Fixture,
    [Parameter(Mandatory)] [string]$Repo
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$Repo = (Resolve-Path -LiteralPath $Repo -ErrorAction Stop).Path
$container = 'ai-agent-test-pg'
$image = 'pgvector/pgvector:0.8.7-pg17-bookworm'
$label = 'local.ai-agent.purpose=postgres-integration'
$evidenceParent = Join-Path $Repo 'runs/study-planner-e2e'
$log = Join-Path $evidenceParent 'postgres-prepare.log'
$python = if ($Python) { (Resolve-Path -LiteralPath $Python).Path } else { Join-Path $Repo '.venv\Scripts\python.exe' }

function Invoke-Checked([string]$Command, [string[]]$Arguments) {
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Command exited with code $LASTEXITCODE."
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $Repo 'pyproject.toml') -PathType Leaf)) {
    throw 'The -Repo path must point to the AI-AGENT checkout.'
}
if ($Mode -eq 'Scenario') {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Run -Mode Prepare first to install the test dependencies.'
    }
    if (-not $Fixture) {
        if (-not $EnvFile) { $EnvFile = Join-Path $Repo 'deploy\assistant.env' }
        $EnvFile = (Resolve-Path -LiteralPath $EnvFile -ErrorAction Stop).Path
    }
    $log = Join-Path $evidenceParent 'idle-priority.log'
}
if ($Mode -eq 'PatchFixture') {
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw 'Run -Mode Prepare first or pass the path to a Python with the postgres extra.'
    }
    $log = Join-Path $evidenceParent 'overdue-fixture.log'
}
[System.IO.Directory]::CreateDirectory($evidenceParent) | Out-Null
Start-Transcript -LiteralPath $log -Append | Out-Null
$previous = @{}
foreach ($key in @('POSTGRES_PASSWORD', 'ASSISTANT_DATABASE_URL',
                    'ASSISTANT_TEST_DATABASE_URL', 'PYTHONUTF8')) {
    $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
}
Push-Location -LiteralPath $Repo
try {
    $engine = Invoke-Checked docker @('version', '--format', '{{.Server.Os}}')
    if ($engine -ne 'linux') {
        throw 'Docker Desktop must be using Linux containers.'
    }
    if ($Mode -eq 'Prepare') {
        Write-Host "Docker Engine: $engine"
    }

    $existing = Invoke-Checked docker @('ps', '-a', '--filter', "name=^/$container$", '--format', '{{.Names}}')
    if (-not $existing) {
        if ($Mode -ne 'Prepare') { throw 'Run -Mode Prepare first.' }
        $env:POSTGRES_PASSWORD = [guid]::NewGuid().ToString('N')
        Invoke-Checked docker @('run', '-d', '--name', $container, '--label', $label,
            '-p', '127.0.0.1:55432:5432', '-e', 'POSTGRES_USER=assistant_test',
            '-e', 'POSTGRES_DB=assistant_test', '-e', 'POSTGRES_PASSWORD', $image)
    }
    $metadata = (Invoke-Checked docker @('container', 'inspect', $container) | ConvertFrom-Json)[0]
    $binding = @($metadata.HostConfig.PortBindings.'5432/tcp')
    if ($metadata.Config.Labels.'local.ai-agent.purpose' -ne 'postgres-integration' -or
        $metadata.Config.Image -ne $image -or $binding.Count -ne 1 -or
        $binding[0].HostIp -ne '127.0.0.1' -or $binding[0].HostPort -ne '55432') {
        throw "Container '$container' already exists with different settings."
    }
    $credential = @($metadata.Config.Env | Where-Object { $_ -clike 'POSTGRES_PASSWORD=*' })
    if ($credential.Count -ne 1 -or $credential[0] -cnotmatch '^POSTGRES_PASSWORD=[a-f0-9]{32}$' -or
        'POSTGRES_USER=assistant_test' -cnotin $metadata.Config.Env -or
        'POSTGRES_DB=assistant_test' -cnotin $metadata.Config.Env) {
        throw "Container '$container' has unexpected credentials or database settings."
    }
    $password = $credential[0].Substring('POSTGRES_PASSWORD='.Length)
    $env:ASSISTANT_DATABASE_URL = "postgresql://assistant_test:$password@127.0.0.1:55432/assistant_test"
    $env:ASSISTANT_TEST_DATABASE_URL = $env:ASSISTANT_DATABASE_URL
    $env:PYTHONUTF8 = '1'
    if (-not $metadata.State.Running) {
        if ($Mode -ne 'Prepare') { throw 'Run -Mode Prepare to start the test container.' }
        Invoke-Checked docker @('start', $container)
    }

    if ($Mode -eq 'Prepare') {
        $ready = $false
        for ($attempt = 0; $attempt -lt 40; $attempt++) {
            & docker exec $container pg_isready -h 127.0.0.1 -U assistant_test -d assistant_test -q
            if ($LASTEXITCODE -eq 0) {
                $ready = $true
                break
            }
            Start-Sleep -Seconds 2
        }
        if (-not $ready) { throw 'PostgreSQL did not become ready.' }
        Invoke-Checked docker @('exec', $container, 'psql', '-X', '-v', 'ON_ERROR_STOP=1',
            '-U', 'assistant_test', '-d', 'assistant_test', '-c', 'CREATE EXTENSION IF NOT EXISTS vector;',
            '-c', "SELECT current_setting('server_version') AS postgres_version, extversion AS vector_version FROM pg_extension WHERE extname = 'vector';")
        if (-not (Test-Path -LiteralPath $python)) {
            Invoke-Checked python @('-m', 'venv', '.venv')
        }
        Invoke-Checked $python @('-m', 'pip', 'install', '-e', '.[postgres,tui]')
        Invoke-Checked $python @('-m', 'pip', 'check')
        Invoke-Checked $python @('-m', 'assistant_lab.application_cli', 'db-init')
        Write-Host 'Test PostgreSQL and Python dependencies are ready.'
    } elseif ($Mode -eq 'PatchFixture') {
        Invoke-Checked $python @((Join-Path $PSScriptRoot 'probe_overdue_patch.py'), '--owner', $Owner,
            '--evidence-parent', $evidenceParent)
    } else {
        $scenarioArgs = @((Join-Path $PSScriptRoot 'probe_idle_priority.py'), '--owner', $Owner,
            '--evidence-parent', $evidenceParent)
        if ($EnvFile) { $scenarioArgs += @('--env-file', $EnvFile) }
        if ($Fixture) { $scenarioArgs += '--fixture' }
        Invoke-Checked $python $scenarioArgs
    }
} finally {
    Pop-Location
    foreach ($key in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($key, $previous[$key], 'Process')
    }
    Stop-Transcript | Out-Null
}
