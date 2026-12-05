# Локальный шлюз моделей и PostgreSQL

Инфраструктура состоит из LiteLLM Proxy и одного PostgreSQL с pgvector. Собственный агентный цикл остаётся в приложении. Команды ниже выполняются из корня проекта в PowerShell 7. Скрипт подготовки не запускает Docker и не меняет исходный `.env` владельца.

## Зафиксированные версии

- `ghcr.io/berriai/litellm:v1.112.1` — опубликованный релиз от 2 декабря 2026 года; точное имя образа приведено в блоке проверки подписи. [Релиз LiteLLM](https://github.com/BerriAI/litellm/releases/tag/v1.112.1).
- `pgvector/pgvector:0.8.7-pg17-bookworm` — версия pgvector 0.8.7 и PostgreSQL 17. Версия расширения опубликована 1 октября 2026 года; этот тег входит в список upstream. [Список Docker-тегов](https://github.com/pgvector/pgvector#docker), [changelog](https://github.com/pgvector/pgvector/blob/v0.8.7/CHANGELOG.md).

В Compose нет `latest`, `main-stable` и автоматического обновления. Пины ссылаются на релизы, но не являются заявлением, что данное сочетание уже прошло проверку на конкретном компьютере. После первого запуска проверяются миграции, роли, выдача ключа и настоящий inference. Обновление версии — отдельное проверяемое изменение; для полностью неизменяемой сборки можно дополнительно закрепить digest реально скачанного образа.

## Подготовка приватных файлов

```powershell
python scripts/bootstrap_lab.py prepare
```

Из прежнего `.env` используются адрес backend, точное имя модели и при наличии его API-ключ. Loopback-адрес заменяется на `host.docker.internal` для обращения из контейнера; это только кандидат маршрута. Имя модели не подменяется другой моделью. Backend-ключ копируется только в приватный `deploy/.env` для gateway → Unsloth, не выводится и не передаётся приложению. У приложения будет собственный scoped key шлюза.

Создаются три файла в `deploy`: `.env` с раздельными паролями и master-ключом, `assistant.env` для приложения и `litellm.config.json` с маршрутами через переменные окружения. Они исключены из Git через `deploy/.gitignore`. В stdout выводятся только статусы. На POSIX приватные файлы создаются с правами `0600`; в Windows действуют унаследованные ACL каталога. Скрипт не настраивает Windows ACL и не шифрует эти файлы.

Повторная команда сохраняет существующие файлы и пароли. Частично созданный набор не перезаписывается: сначала нужно восстановить конфигурацию, сохранив уже созданные секреты. Изменение пароля в `.env` не меняет пароль в существующей базе. Не удаляйте volume для восстановления подключения без отдельного решения о потере данных.

Порты по умолчанию: gateway — `127.0.0.1:4000`, PostgreSQL — `127.0.0.1:5434`. При занятом порте на первом запуске доступны `--gateway-port` и `--postgres-port`. Имя модели и маршрут можно задать явно через `--model` и `--upstream-base-url`; в аргументы команд не передают ключи.

До выдачи scoped key поле `ASSISTANT_API_KEY` в `assistant.env` пустое. В приложение не передаётся master-ключ.

## Запуск сервисов

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml config --quiet
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d
docker compose --env-file deploy/.env -f deploy/compose.yaml ps
```

`config --quiet` проверяет Compose без печати развёрнутых паролей. Не публикуйте обычный вывод `compose config`, inspect environment или содержимое приватных файлов.

Начальная инициализация PostgreSQL выполняется только на пустом volume. Администратор `lab_admin` создаёт две базы и две несуперпользовательские роли:

| База | Роль | Назначение |
| --- | --- | --- |
| `litellm` | `litellm` | Собственные таблицы шлюза и его миграции Prisma |
| `assistant` | `assistant` | История, задачи, память и миграции нашего приложения |

В `assistant` администратор заранее создаёт расширение `vector`. Роли не могут создавать роли или базы, а доступ `PUBLIC` к обеим базам отозван. Приложение не использует административную роль и не получает пароль базы LiteLLM. На init используется экранирование SQL-идентификаторов и литералов средствами psql.

## Ключ приложения

После готовности gateway:

```powershell
python scripts/bootstrap_lab.py provision-key
```

Команда обращается только к настроенному loopback gateway, не следует HTTP redirects и не использует системный HTTP proxy. Master читается локально из `deploy/.env` исключительно для `/key/generate`. Полученный ключ разрешает только настроенные aliases моделей и сохраняется в `deploy/assistant.env`, без вывода в терминал. Повторный запуск сохраняет существующий ключ. При ошибке нет fallback на master.

Если gateway успел создать ключ, но запись файла завершилась ошибкой, перед повтором проверьте и отзовите лишний ключ `assistant-runtime` в Admin UI. Для входа в локальный Admin UI `http://127.0.0.1:4000/ui` используется административная конфигурация из приватного файла, а не ключ приложения.

Рабочий профиль приложения загружается из `deploy/assistant.env` (однократная CLI тоже выбирает его по умолчанию). Он указывает на gateway alias `assistant-local` и роль `assistant` в собственной базе. Старый корневой `.env` служит источником настроек backend при подготовке. Прямые обращения к модели из прежней CLI отключены.

По умолчанию подготовка задаёт окно 8192 токена, ответ 1024 токена и бюджет чтения 4096 байт. Для нового профиля можно указать `--context-tokens 23808`; для существующего изменить только `ASSISTANT_CONTEXT_TOKENS` в приватном `deploy/assistant.env`. Сейчас локально выставлено 23808 — точное окно, возвращаемое API Unsloth после изменения настроек владельцем. Это отдельная настройка от размера ответа и файлового бюджета.

ID модели берётся из `/v1/models`. У текущего backend это `unsloth/Qwen3-14B-GGUF`, хотя интерфейс показывает загруженную квантовку `UD-Q5_K_XL`. Для первичной подготовки используйте `--model unsloth/Qwen3-14B-GGUF`, если старый `.env` указывает другую модель. Исправление API ID не переключает загруженные веса. Адрес и имя модели в уже созданном `deploy/.env` можно изменить с последующим `docker compose --env-file deploy/.env -f deploy/compose.yaml up -d gateway`; пароли и salt при этом сохраняются.

## Проверка маршрута к Unsloth на Windows

API, доступное как `127.0.0.1:8888` на Windows, не обязательно доступно контейнеру по `host.docker.internal:8888`. Если Unsloth слушает только loopback, нужны доступный из Docker интерфейс и подходящее ограниченное правило firewall либо доверенный локальный relay. Не следует открывать backend во внешнюю сеть без необходимости.

После запуска gateway выполните проверку из него:

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml exec -T gateway python /opt/lab/diagnose_upstream.py
```

Она читает `/models`, проверяет доступность выбранного ID и печатает только статусы. Успех доказывает маршрут контейнер → backend и наличие модели. Поддержку native tool calling, generation и корректного `usage` проверяют отдельно настоящим запросом приложения. Недоступный backend не заменяется автоматически другой моделью или прямым обращением из агента.

## Эмбеддинги и бюджеты

Чат-модель не объявляется эмбеддером автоматически. Сейчас подключена уже скачанная `unsloth/embeddinggemma-2`: Unsloth обслуживает её отдельным RAG backend на CPU через тот же API `http://127.0.0.1:8888/v1`, сохраняя Qwen на GPU. В интерфейсе это **Settings → General → Documents & RAG → Embedding model** и выбор устройства CPU. Модель загружается по первому запросу, второй сервер вручную запускать не требуется. Порядок соответствует [руководству Unsloth](https://unsloth.ai/docs/models/embeddinggemma-2).

Для существующего подготовленного deployment есть `configure-embedding`. Он меняет только embedding-маршрут и связанные параметры, не регенерирует пароли, salt или ключ приложения:

```powershell
python scripts/bootstrap_lab.py configure-embedding `
  --model unsloth/embeddinggemma-2 `
  --base-url http://127.0.0.1:8888/v1 `
  --identity 'unsloth/embeddinggemma-2-GGUF@031f0d4b35536f69ab3509d4893c923264fcf253/F16:search-v1:768' `
  --profile embeddinggemma2 `
  --use-unsloth-key
docker compose --env-file deploy/.env -f deploy/compose.yaml up -d gateway
# После готовности gateway:
python scripts/bootstrap_lab.py provision-key
```

Последняя команда синхронизирует разрешённые aliases существующего scoped key (`assistant-local`, `assistant-embedding`), сохраняя его идентичность и накопленный расход. `--use-unsloth-key` явно разрешает использовать уже сохранённый приватный ключ Unsloth для embedding backend; значение ключа не появляется в командной строке. Для другого backend доступен `--api-key-env ИМЯ_ПЕРЕМЕННОЙ`; старый секрет автоматически на новый адрес не отправляется.

В приложении `ASSISTANT_EMBEDDING_MODEL` задаёт alias, `ASSISTANT_EMBEDDING_PROFILE=embeddinggemma2` — разные префиксы вопроса и документа, `ASSISTANT_EMBEDDING_ID` — стабильное обозначение весов и формата векторов. После смены embedding-конфигурации нужен новый ID и отдельная переиндексация разрешённых заметок. Сама команда не скачивает веса и не меняет настройки Unsloth.

Для первичной подготовки также остаются `--embedding-model` и `--embedding-base-url`; без embedding-настроек память явно недоступна. Подробный смысл параметров, CLI-примеры и фактические ограничения длины: [EMBEDDINGS.md](EMBEDDINGS.md). Архитектурное окно модели 8192 не равно текущему лимиту встроенного GGUF backend; длинные входы отвергаются с `truncate=false`, автоматического разбиения пока нет.

Для локального backend тариф настроен как нулевая оплата API. Это не оценка электроэнергии или стоимости оборудования. LiteLLM сохраняет tokens и время, но денежный лимит при нулевой цене не защищает от бесконечной генерации. Общий лимит токенов/запросов задачи реализует наше приложение; gateway key также имеет RPM/TPM-ограничения. [Бюджеты LiteLLM](https://docs.litellm.ai/docs/proxy/budgets).

В spend logs отключено хранение prompts/responses; остаются метаданные расхода. Эти настройки не освобождают приложение от собственной политики логирования и хранения истории. [Параметры proxy](https://docs.litellm.ai/docs/proxy/config_settings).

## Локальная трассировка OpenTelemetry + Phoenix

Phoenix запускается отдельно от модели и шлюза. Для него используется третья
база `phoenix` и отдельная несуперпользовательская роль на существующем
PostgreSQL. Данные не попадают в базу ассистента или LiteLLM. Версия контейнера
закреплена: `arizephoenix/phoenix:version-22.1.0-nonroot`.

Для уже подготовленного проекта:

```powershell
python scripts/bootstrap_lab.py configure-tracing
python scripts/bootstrap_lab.py provision-tracing-db
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing config --quiet
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing up -d phoenix
```

`configure-tracing` дополняет приватные файлы, не меняет существующие пароли,
salt, ключи или маршруты моделей и не запускает сервисы. Порт можно задать
через `--phoenix-port`, имя проекта — через `--project`. Приложение получает:

```dotenv
ASSISTANT_TRACING_ENABLED=true
ASSISTANT_OTLP_ENDPOINT=http://127.0.0.1:6006/v1/traces
ASSISTANT_TRACE_PROJECT=assistant-lab
```

Пароль и DSN Phoenix находятся только в приватном `deploy/.env`; в профиль
приложения они не передаются. Установку optional tracing-зависимостей и
инструментирование приложения описывает документация трассировки.

Initdb-скрипт создаёт Phoenix только на новом пустом volume. Для существующего
volume нужен `provision-tracing-db`: он создаёт недостающие роль и базу, а
существующие проверяет без `DROP`, сброса паролей и присвоения чужих объектов.
Существующая роль должна подтвердить вход сохранённым паролем; при постороннем
владельце, повышенных правах или неизвестном пароле операция прекращается.
Команда использует административный пароль только во время bootstrap и
подавляет сырые ошибки подключения. Не удаляйте volume для этой миграции.

UI и HTTP OTLP collector доступны по `http://127.0.0.1:6006` и `/v1/traces`.
Профиль рассчитан на локальную машину: порт опубликован только на loopback,
авторизация Phoenix выключена. Внешние ресурсы и UI-телеметрия отключены;
LLM-провайдеры, встроенные sandbox backend и MCP Phoenix также выключены.
Phoenix не получает ключей моделей, Docker socket или исходных проектов.
Если DSN не настроен, контейнер завершается до запуска вместо перехода на
SQLite. Самостоятельно включать штатный OTel callback LiteLLM не нужно:
приложение передаёт только разрешённые метаданные своих запросов к шлюзу.

Основа настроек: [официальный Docker guide](https://arize.com/docs/phoenix/self-hosting/deployment-options/docker),
[отключение внешних ресурсов](https://github.com/Arize-ai/phoenix/blob/arize-phoenix-v22.1.0/docs/phoenix/self-hosting/security/privacy.mdx).

## Остановка и данные

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml stop
```

Сервисы не имеют политики автоматического перезапуска. Данные PostgreSQL сохраняются в named volume. Compose не монтирует домашние каталоги или исходные проекты в gateway/database. Контейнеры исполнения shell описаны отдельно в документации sandbox и не получают эти ключи, БД или Docker socket.
