# Запуск из текущего состояния

Инструкция для уже подготовленной локальной установки, 6 декабря 2026 года.
Виртуальное окружение и приватные профили `deploy/.env`, `deploy/assistant.env`
уже существуют. Повторно создавать `.venv`, запускать `prepare` или выдавать
новый ключ через `provision-key` для обычного запуска не нужно.

Все команды ниже выполняются в PowerShell из корня проекта. В каждом новом
терминале сначала перейди в его каталог, подставив свой путь:

```powershell
Set-Location "<папка-проекта>"
```

## 1. Docker и Unsloth

Запусти Docker Desktop и дождись готовности Linux-контейнеров. В Unsloth Studio
загрузи `unsloth/Qwen3-14B-GGUF` и включи API по текущему адресу
`http://127.0.0.1:8888/v1`. Текущий профиль агента рассчитан на контекст
**23 808 токенов**. Ключи уже находятся в приватной конфигурации; в команды
или сообщения их переносить не нужно.

Для памяти в Unsloth должна быть выбрана `unsloth/embeddinggemma-2` в настройках
**Documents & RAG**, устройство CPU. Она обслуживается через тот же API и
загружается при первом embedding-запросе. Отдельный сервер вручную не нужен.

Подними существующие сервисы:

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing --profile search config --quiet
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing --profile search up -d
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing --profile search ps
```

В списке должны работать `postgres`, `gateway`, `phoenix`, `searxng`;
после запуска дождись состояния `healthy`. Проверка `config --quiet` не печатает
развёрнутые секреты. Обычный вывод `compose config` для диагностики не нужен.

| Сервис | Текущий адрес |
| --- | --- |
| Unsloth API | `http://127.0.0.1:8888/v1` |
| LiteLLM API | `http://127.0.0.1:4000/v1` |
| PostgreSQL | `127.0.0.1:5434` |
| Phoenix | [http://127.0.0.1:6006](http://127.0.0.1:6006) |
| SearXNG | [http://127.0.0.1:8088](http://127.0.0.1:8088) |

Готовность SearXNG можно проверить без поискового запроса:

```powershell
Invoke-WebRequest http://127.0.0.1:8088/healthz
```

Если gateway здоров, но модель не отвечает, проверь маршрут контейнера к Unsloth:

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml exec -T gateway python /opt/lab/diagnose_upstream.py
```

## 2. Worker — отдельный терминал

```powershell
.\.venv\Scripts\python.exe -m assistant_lab.application_cli --env-file deploy/assistant.env --owner local-owner worker --loop
```

Оставь процесс работать: он забирает поручения из очереди и вызывает модель.
TUI сама обычный worker не запускает. Для этого профиля достаточно одного
рабочего процесса; перед повторным запуском останови прежний.

Для общей очереди и фонового развития Study Planner запусти этот worker
с тем же профилем и владельцем вместо команды `worker --loop` выше:

```powershell
.\.venv\Scripts\python.exe -m assistant_lab --env-file deploy/assistant.env --owner local-owner --idle --idle-interval 30
```

В этом режиме поручения TUI и Telegram обрабатываются первыми. При свободной
очереди worker развивает Study Planner. Для уже привязанного бота запусти
доставку отчётов в отдельном терминале с тем же профилем:

```powershell
.\.venv\Scripts\python.exe -m assistant_lab.channels.telegram --env-file deploy/assistant.env --owner local-owner poll
```

Для первой привязки используй [инструкцию Telegram](TELEGRAM.md).

### OpenRouter как провайдер модели

Рабочий профиль также может направлять запросы модели напрямую в OpenRouter
через стандартный HTTP-клиент Python. Укажи в приватном `deploy/assistant.env`
адрес `ASSISTANT_GATEWAY_URL=https://openrouter.ai/api/v1`, ID модели с поддержкой
tool calling в `ASSISTANT_MODEL` и её ключ OpenRouter в `ASSISTANT_API_KEY`.
Сохрани существующий `ASSISTANT_DATABASE_URL`. Если профиль содержит локальный
alias `assistant-embedding`, очисти `ASSISTANT_EMBEDDING_MODEL` до настройки
совместимой модели эмбеддингов для выбранного провайдера.

## 3. TUI — второй терминал

```powershell
.\.venv\Scripts\python.exe -m assistant_lab.tui --env-file deploy/assistant.env --owner local-owner
```

Нажми **Ctrl+N**, чтобы создать разговор, или **Ctrl+L**, чтобы выбрать прежний.
Поручение вводится в поле сообщения. **Ctrl+P** открывает действия интерфейса.
Одинаковые профиль и `--owner local-owner` связывают TUI и worker с одной историей.
Для настоящей модели параметр `--mock` не добавляй.

Примеры отдельных поручений для ручной проверки:

- «Найди официальную документацию Python о venv и дай ссылки» — поиск SearXNG.
- «Запомни: мой учебный проект называется Atlas» — явная запись памяти.
- В новом разговоре: «Как называется мой учебный проект?» — поиск памяти.

Обычный чат не получает файловый доступ к произвольной папке. Для обзора
проект выбирается явно через `--project`; это чтение и отдельный отчёт.
Для редактирования и shell сначала создаётся отобранная копия через
`workspace_cli`, затем в TUI выбирается **Ctrl+P → Выбрать снимок sandbox**.
В режиме Git снимок создаётся с `--git`. Порядок команд: [SANDBOX.md](SANDBOX.md).
Оригинальные проекты автоматически не импортируются и не изменяются.

## 4. Google Calendar и напоминания

Календарные инструменты доступны в **обычном чате**. Если выбран снимок
проекта, сначала сними привязку через выбор «Обычный чат».

Если OAuth Desktop app JSON ещё не добавлен, выполни шаги
[GOOGLE_CALENDAR.md](GOOGLE_CALENDAR.md). После скачивания файла импортируй его:

```powershell
.\.venv\Scripts\python.exe scripts/configure_google_calendar.py --client-file "C:\путь\к\client.json"
```

В TUI открой **Ctrl+P → Google Calendar → Подключить Google Calendar**.
Заверши вход в браузере на этом компьютере. Подключение на телефоне не требуется.
После первоначальной настройки перезапусти worker и TUI; после успешного входа
повтори календарное поручение. Сначала можно попросить только показать события.

Напоминания сохраняются в БД, но для доставки сообщений нужен отдельно
работающий Telegram polling/webhook и привязанный владелец. Он не запускается
командами выше. Подключение и запуск: [TELEGRAM.md](TELEGRAM.md).
Список доступных действий: [INTERFACES.md](INTERFACES.md).

## Остановка и следующий запуск

Из TUI выйди через **Ctrl+Q**. Для штатной остановки worker дождись завершения
текущей задачи и нажми **Ctrl+C** в его терминале. При необходимости останови
сервисы, сохранив данные:

```powershell
docker compose --env-file deploy/.env -f deploy/compose.yaml --profile tracing --profile search stop
```

При следующем запуске повтори шаги 1–3. Команда удаления volumes не нужна:
в них остаются БД, история и служебные данные. OAuth-подключение хранится между
запусками, пока разрешение действительно; режим Google **External / Testing**
может потребовать нового входа через семь дней.

Фактически выполненные проверки и их ограничения: [VERIFICATION.md](VERIFICATION.md).
