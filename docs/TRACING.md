# Трассировка OpenTelemetry и Phoenix

Трассировка показывает одну попытку исполнения задачи как дерево операций:
планировщик, этапы, шаги агента, память, вызовы модели и инструменты. Одна
операция называется span, связанное дерево — trace. JSONL остаётся журналом
событий, а PostgreSQL/LiteLLM — источником учёта расхода.

## Локальный запуск

```powershell
python -m pip install -e '.[postgres,tracing]'
python scripts/bootstrap_lab.py configure-tracing
python scripts/bootstrap_lab.py provision-tracing-db
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing up -d phoenix
```

Phoenix закреплён на версии `22.1.0-nonroot`. Интерфейс и OTLP HTTP доступны
на [локальном порту 6006](http://127.0.0.1:6006); в интерфейсе выбери проект
`assistant-lab`. Проект появится после первого выполнения с включённой
трассировкой. Сам worker запускается привычной командой:

```powershell
python -m assistant_lab.application_cli worker --once
```

`configure-tracing` добавляет параметры в приватные профили, сохраняя прежние
ключи и пароли. `provision-tracing-db` создаёт или проверяет отдельную роль и
БД `phoenix` на существующем PostgreSQL. Для существующего volume эта команда
нужна: initdb-скрипты выполняются только при первоначальном создании сервера.
Удалять volume не требуется. У приложения нет доступа к базе Phoenix, а у
Phoenix нет административных прав или ключей моделей.

В приватном `deploy/assistant.env`:

```dotenv
ASSISTANT_TRACING_ENABLED=true
ASSISTANT_OTLP_ENDPOINT=http://127.0.0.1:6006/v1/traces
ASSISTANT_TRACE_PROJECT=assistant-lab
```

Без флага трассировка выключена и SDK не требуется. `--demo` сохраняет режим
без сети даже при включённом личном профиле. Адрес экспортера ограничен
loopback, без учётных данных в URL, перенаправлений и системного HTTP proxy.
Phoenix доступен локально без авторизации; эта конфигурация не предназначена
для публикации порта в интернет. Внешние ресурсы, UI-телеметрия, LLM-провайдеры,
sandbox и MCP самого Phoenix отключены.

## Что видно в дереве

```text
task.lifecycle
└─ task.execute
   ├─ planner.plan → gateway.request
   ├─ workflow.run
   │  └─ workflow.stage → agent.run
   │     ├─ agent.step → gateway.request
   │     └─ tool.execute
   └─ memory.recall / memory.remember → gateway.request
```

Это схема доступных ветвей: состав зависит от режима задачи. Workflow и чат
с памятью не получают все инструменты одновременно. При сжатии истории есть
`context.compaction` с дочерним запросом к модели.

Сохраняются длительность, результат операции, ID задачи/попытки/запроса,
этап, скилл, имя инструмента, модель, назначение запроса и счётчики токенов.
Gateway span включает реальный HTTP round trip, чтение usage и проверку
ответа: обрезанная генерация отмечается ошибкой, даже если HTTP завершился.
Связанные события JSONL получают `trace_id` и `span_id`; результат задачи в БД
также содержит эти идентификаторы. Справку по задаче можно получить командой
`python -m assistant_lab.application_cli task ID`.

В трассы не передаются поручения, история, тексты заметок и исходников,
аргументы инструментов, shell-команды, ответы моделей, тела ошибок и stacktrace.
Перед экспортом повторно применяется точный whitelist атрибутов и удаляются
известные секреты. Стандартное автоматическое инструментирование HTTP/LLM
не включено. Провайдер SDK выделен для приложения и не заменяет глобальный
provider других библиотек; его контекст явно активируется для worker.

## Расход и ошибки экспорта

Канонические LLM-токены записываются один раз — на `gateway.request`.
У embedding spans модель и usage доступны в метаданных `assistant.*`.
Полный финансовый/токенный учёт остаётся в PostgreSQL/LiteLLM и существующем
дашборде: trace не является вторым счётчиком оплаченных запросов. Локальная
стоимость оборудования не рассчитывается автоматически.

Экспорт работает пакетами с ограниченной очередью и временем ожидания.
Однократные CLI вызывают `force_flush` перед выходом. Если Phoenix недоступен,
основная задача продолжает работу, но spans могут быть потеряны. Ошибки
экспорта учитываются в `TracingHandle.export_failures`; `force_flush` возвращает
неуспех при потерях. Это отдельная политика от обязательного учёта usage:
ошибка записи расхода по-прежнему прерывает модельный вызов.

## Граница трассировки LiteLLM

Внутренние auth/router/DB spans прокси пока выключены. В закреплённой
LiteLLM `1.112.1` штатные OTel callbacks могут включать текст исключений даже
при `NO_CONTENT`, поэтому одного отключения промптов недостаточно для нашего
правила метаданных. Наш клиент уже показывает реальное обращение к gateway,
а HTTP `traceparent` передаётся для будущего безопасного подключения прокси.
Перед включением его callbacks потребуется отдельная фильтрация ошибок и
проверка отсутствия двойного учёта токенов.

Основа: [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/instrumentation/),
[Phoenix Docker](https://arize.com/docs/phoenix/self-hosting/deployment-options/docker),
[OpenInference attributes](https://github.com/Arize-ai/openinference/blob/main/spec/attributes/semantic-conventions.md),
[LiteLLM OTel](https://docs.litellm.ai/docs/observability/opentelemetry_integration).

## Точечные проверки

```powershell
python -m unittest discover -s tests -p test_telemetry.py -q
python -m unittest discover -s tests -p test_tracing_setup.py -q
python -m unittest discover -s tests -p test_tracing_integration.py -q
```

Проверяются дерево и корреляция, HTTP traceparent, отсутствие приватных
payload/exception данных, ошибки генерации и недублированный учёт токенов.
С настоящими Qwen/EmbeddingGemma и Phoenix проверены workflow обзора,
сохранение заметки и ответ нового разговора по памяти. Phoenix принял 30 spans
в трёх трассах, приватные маркеры в них не обнаружены. Полный регрессионный
прогон после этих изменений оставлен перед публикацией по решению владельца.
