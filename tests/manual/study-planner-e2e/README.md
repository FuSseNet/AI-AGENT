# Проверка фонового режима Study Planner на Windows

Сценарий проверяет MVP в ветке `feature/assistant-owner-queue`. Живая модель через Unsloth и LiteLLM выбирает представление Study Planner. В момент первой публикации тестовое TUI отправляет поручение в PostgreSQL. Агент уступает ему приоритет, выполняет его, возвращается к фоновой работе и публикует представление.

## Что понадобится

- Windows с Docker Desktop в режиме **Linux containers**, PowerShell 7, Git и Python 3.11 или новее. Для чистого прогона подойдёт Windows x64 с Python 3.12.
- Доступ к репозиторию `FuSseNet/AI-AGENT`, PyPI, Docker Hub и GHCR.
- Запущенный Unsloth Studio или Desktop, модель с поддержкой структурированных tool calls и доступный OpenAI-совместимый API. Для воспроизведения подойдёт Qwen3 14B GGUF, если хватает ресурсов для её запуска. Берите точный ID из API. В нашей конфигурации это `unsloth/Qwen3-14B-GGUF`.

| Образ | Как получить | Когда нужен |
| --- | --- | --- |
| `pgvector/pgvector:0.8.7-pg17-bookworm` | Docker скачает при первом запуске с Docker Hub | База LiteLLM и отдельная база теста |
| `ghcr.io/berriai/litellm:v1.112.1` | Compose скачает из GHCR | Шлюз к Unsloth |
| `assistant-lab-sandbox:1` | Собрать из `deploy/sandbox/Dockerfile`, команда в конце | Отдельная проверка sandbox |

## 1. Открыть рабочую ветку

Откройте **PowerShell 7** под своей учётной записью. Пройдите шаги в одном окне.
Для чистого прогона клонируйте ветку в новую папку. Если репозиторий уже
открыт на актуальной `feature/assistant-owner-queue`, вместо клонирования
укажите путь к рабочей копии в `$repo` и выполните команды от `Set-Location`.

```powershell
$repo = Join-Path $HOME ('ai-agent-e2e-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
git clone --branch feature/assistant-owner-queue --single-branch https://github.com/FuSseNet/AI-AGENT.git $repo
if ($LASTEXITCODE -ne 0) { throw 'Проверьте доступ к репозиторию.' }

Set-Location -LiteralPath $repo
git status --short --branch
git log -1 --oneline
$runner = Join-Path $repo 'tests/manual/study-planner-e2e/verify-postgres.ps1'
$python = Join-Path $repo '.venv/Scripts/python.exe'
$env:PYTHONUTF8 = '1'
```

Запишите хеш коммита из `git log -1`, чтобы приложить его к результатам проверки.

## 2. Подготовить тестовую базу и Python

Запустите Docker Desktop.

```powershell
docker version --format '{{.Server.Os}}'
docker compose version
python --version
```

Ответ сервера Docker должен быть `linux`. Если `python` не находится или открывает Microsoft Store, используйте установленный Python через `py -3.12 -m venv .venv` или поправьте PATH.

```powershell
& $runner -Mode Prepare -Repo $repo
```

Скрипт подготовит `.venv` и установит зависимости приложения с Textual и PostgreSQL. Создаст или запустит совместимый контейнер `ai-agent-test-pg` на `127.0.0.1:55432`, включит `vector` и применит схему приложения. Ожидается `Test PostgreSQL and Python dependencies are ready.`. Для прогона используется эта отдельная тестовая база. У LiteLLM будет собственный контейнер PostgreSQL, по умолчанию на порту `5434`.

Если уже есть контейнер `ai-agent-test-pg` с другими настройками или занят порт `55432`, выясните, что использует имя или порт, прежде чем повторять команду. Подготовка сверяет метку, образ и порт существующей базы.

## 3. Загрузить модель и проверить порт Unsloth

В Unsloth загрузите модель для чата. Отправьте одно сообщение, дождитесь ответа и оставьте приложение и модель запущенными. Укажите фактический порт локального API. Здесь используется `8888`.

```powershell
$backend = 'http://127.0.0.1:8888/v1'
$backendKey = $null
try {
    $reply = Invoke-RestMethod -Uri "$backend/models" -NoProxy -TimeoutSec 10 -ErrorAction Stop
} catch {
    $httpStatus = [int]$_.Exception.Response.StatusCode
    if ($httpStatus -notin @(401, 403)) { throw }
    $backendKey = Read-Host 'Ключ API Unsloth' -MaskInput
    $headers = @{ Authorization = "Bearer $backendKey" }
    $reply = Invoke-RestMethod -Uri "$backend/models" -Headers $headers -NoProxy -TimeoutSec 10 -ErrorAction Stop
    Remove-Variable headers
}
$reply.data | Select-Object -ExpandProperty id
$model = Read-Host 'Введите точный ID загруженной модели из списка'
if ($model -cnotin @($reply.data.id)) { throw 'Введённый ID отсутствует в API Unsloth.' }
```

При тайм-ауте проверьте, запущен ли API и правильно ли указан порт. Если `401` или `403` сохраняется после ввода ключа, проверьте права ключа на доступ к модели.

## 4. Поднять LiteLLM

Из корня клона сгенерируйте приватный профиль. Ключ Unsloth передаётся bootstrap только через временную переменную окружения. Ключ приложения для LiteLLM выдаётся отдельно.

```powershell
$previousKey = [Environment]::GetEnvironmentVariable('ASSISTANT_API_KEY', 'Process')
try {
    $env:ASSISTANT_API_KEY = if ($backendKey) { $backendKey } else { 'local-not-secret' }
    & $python scripts/bootstrap_lab.py prepare --model $model --upstream-base-url $backend
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось подготовить профиль gateway.' }
} finally {
    [Environment]::SetEnvironmentVariable('ASSISTANT_API_KEY', $previousKey, 'Process')
    Remove-Variable backendKey, previousKey -ErrorAction SilentlyContinue
}

$compose = @('--project-name', 'study-planner-e2e', '--env-file', 'deploy/.env', '-f', 'deploy/compose.yaml')
docker compose @compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Проверьте конфигурацию Compose.' }
docker compose @compose up -d --wait --wait-timeout 360 postgres gateway
if ($LASTEXITCODE -ne 0) { throw 'Не удалось дождаться PostgreSQL или LiteLLM.' }
docker compose @compose ps
```

Первый запуск скачает образы и выполнит инициализацию. Если порты `4000` или `5434` заняты, на первой настройке можно передать `--gateway-port` и `--postgres-port` в `prepare`. Если профиль уже создан, повторный `prepare` сохраняет его. Используйте согласованную существующую конфигурацию или новый чистый клон с нужными портами.

Проверьте доступ из контейнера LiteLLM к Unsloth и сгенерируйте ключ для приложения.

```powershell
docker compose @compose exec -T gateway python /opt/lab/diagnose_upstream.py
if ($LASTEXITCODE -ne 0) { throw 'LiteLLM не видит Unsloth с выбранным ID модели.' }

& $python scripts/bootstrap_lab.py provision-key
if ($LASTEXITCODE -ne 0) { throw 'Не удалось выдать ключ приложения.' }

$gatewayProfile = Join-Path $repo 'deploy/assistant.env'
& $python -m assistant_lab --env-file $gatewayProfile --check
if ($LASTEXITCODE -ne 0) { throw 'Приложение не смогло обратиться к LiteLLM.' }
```

Ожидается `OK: backend is reachable from container and configured model is available.` в диагностике контейнера и alias `assistant-local` в выводе `--check`.

Если Windows видит `/v1/models`, а контейнер получает тайм-аут, проверьте доступ Unsloth из Docker Desktop через `host.docker.internal`. Bootstrap подставляет этот хост в конфигурацию контейнера. Если API слушает только loopback и Docker не достаёт до него, используйте доступный из Docker интерфейс с ограниченным доступом или локальный relay, как описано в `docs/LOCAL_SETUP.md`. Если `--check` использует неожиданный адрес или ключ, проверьте имена переменных `Get-ChildItem Env:ASSISTANT_* | Select-Object -ExpandProperty Name`. Переменные процесса имеют приоритет над профилем.

## 5. Прогнать E2E без fixture

```powershell
& $runner -Mode Scenario -Repo $repo -EnvFile $gatewayProfile -Owner 'live-check'
```

Сценарий сам запускает `--idle` и имитирует ввод поручения в TUI у нового тестового владельца. Он выводит каталог результатов и останавливается после обработки доступных представлений. Ожидаемая последовательность:

1. `Evidence directory: …` и `Model: configured gateway`.
2. `Publication paused after preparing: …` — первый выбор живой модели.
3. `TUI submission: …, queued` — поручение помещено в PostgreSQL.
4. `Verified idle_deferred, then task … completed, then prepared …` — приоритет поручения и возобновление фоновой работы.
5. `PASS: TUI task … completed and Study Planner published …` — есть опубликованный комплект.

Модель может предложить `upcoming`, `completed` или `by-subject`. После выполнения поручения она может выбрать другое представление. Это допустимо, если оно прошло проверку и опубликовано с отчётом.

## 6. Открыть результат

Вставьте путь из `Evidence directory`. Для имени представления возьмите последний компонент пути из строки `PASS`.

```powershell
$evidence = Read-Host 'Путь из Evidence directory'
$view = Read-Host 'Имя представления из PASS'
$catalog = Join-Path $evidence 'study_planner/views'
$viewDir = Join-Path $catalog $view
Get-Content -Encoding utf8 -LiteralPath (Join-Path $viewDir 'view.json')
Get-Content -Encoding utf8 -LiteralPath (Join-Path $viewDir 'report.md')
& $python -m study_planner --catalog $catalog --view $view
```

Сценарий сохраняет результаты в `runs/study-planner-e2e/` внутри клона. После
выполнения поручения первый worker завершается. Проверка читает из PostgreSQL
статус `paused`, затем запускает новый worker. В JSONL той же попытки видны
`idle_deferred`, `idle_resumed` и `idle_published`. В dashboard сохраняются ID
задачи, номер попытки и история `running → paused → running → completed`.
В `report.md` записан ID журнала опубликованной попытки.

При ошибке посмотрите `runs/study-planner-e2e/idle-priority.log` и последние события из нового каталога. Отправьте нам хеш коммита, ID модели, `PASS` или первую ошибку, первое выбранное и опубликованное представления (если были) и путь `Evidence directory`. Профили `deploy/.env` и `deploy/assistant.env` содержат секреты и остаются на компьютере.

Если лог сообщает, что модель ответила без `propose_view`, проверьте поддержку структурированных tool calls. Если модель отвечает слишком медленно, прогрейте её и сверяйте события gateway. Подготовка первого представления ограничена 180 секундами, продолжение после поручения — 240 секундами в данном сценарии.

## Отдельно. Собрать и проверить sandbox

Выполняйте из корня клона, если нужен сам sandbox. Сборка скачает базовый образ с Microsoft Container Registry и установит пакеты из Ubuntu. Публиковать собранный образ в реестр для этого шага не требуется.

```powershell
docker build --tag assistant-lab-sandbox:1 --file deploy/sandbox/Dockerfile deploy/sandbox
if ($LASTEXITCODE -ne 0) { throw 'Сборка sandbox завершилась ошибкой.' }
docker image inspect assistant-lab-sandbox:1 --format '{{.Id}}'

$previousSandboxTests = [Environment]::GetEnvironmentVariable('ASSISTANT_SANDBOX_DOCKER_TESTS', 'Process')
try {
    $env:ASSISTANT_SANDBOX_DOCKER_TESTS = '1'
    & $python -m unittest discover -s tests -p test_sandbox_docker.py -v
} finally {
    [Environment]::SetEnvironmentVariable('ASSISTANT_SANDBOX_DOCKER_TESTS', $previousSandboxTests, 'Process')
}
```

Документация проекта — `docs/LOCAL_SETUP.md`, `docs/PET_PROJECT.md` и `docs/SANDBOX.md`. Справка по продуктам — [Unsloth](https://www.unsloth.ai/) и [Docker Compose](https://docs.docker.com/reference/cli/docker/compose/up/).
