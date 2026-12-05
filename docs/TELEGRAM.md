# Один разговор в Telegram и CLI

Один бот обслуживает одного владельца. В каждом связанном разговоре сообщения CLI появляются в отдельной теме без звука. Ниже команды для PowerShell из корня проекта.

## BotFather и локальные файлы

### Управление из TUI

Установите оба набора зависимостей: `python -m pip install -e ".[tui,telegram]"`.
Для существующего тестового бота запустите из корня проекта:

```powershell
.\.venv\Scripts\python -m assistant_lab.tui --env-file runs/telegram-smoke.env --owner telegram-smoke --mock
```

Нажмите **Ctrl+P → Telegram: подключить бота → Запустить / получить ссылку**.
При первом подключении откройте ссылку и нажмите Start, затем «Обновить состояние».
Для уже привязанного владельца панель показывает ссылку на бота и, если в TUI выбран
разговор, переход к его теме. Поручения обоих каналов используют один профиль.
Для этого теста достаточно встроенного mock-worker TUI. В обычном режиме нужен worker
того же владельца и БД. Закрытие окна TUI завершает встроенный mock-worker; polling
работает отдельным процессом. Чтобы остановить его, выберите «Остановить polling».
После обновления со старой версии один раз остановите прежний polling вручную:
он ещё не поддерживает управление из панели.

1. В [@BotFather](https://t.me/BotFather) создайте тестового бота командой `/newbot`. Откройте настройки этого бота и включите **Topics / Forum Topic Mode** для личного чата. Создание тем пользователями можно оставить выключенным: темы создаёт бот.
2. В корневом `.env` заполните `ASSISTANT_TELEGRAM_TOKEN` токеном из BotFather. Для первой настройки можно скопировать `.env.example` в `.env`. Переменная окружения с тем же именем имеет приоритет. Параметр `--env-file` по-прежнему выбирает профиль БД приложения.
3. Установите зависимости в окружение проекта, если они ещё не установлены:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python -m pip install -e ".[telegram]"
   ```

## Подготовка прогона без LLM

Нужен PostgreSQL с расширением vector. Для текущего локального прогона подготовлены контейнер `assistant-telegram-smoke-db` и приватный профиль `runs/telegram-smoke.env`. После остановки контейнер можно запустить командой `docker start assistant-telegram-smoke-db`. Для повторения на другой машине используйте БД из [LOCAL_SETUP.md](LOCAL_SETUP.md) и замените путь профиля на `deploy/assistant.env`. В режиме smoke достаточно заполненного `ASSISTANT_DATABASE_URL`.

Во всех терминалах используйте один профиль и владельца. Для примеров ниже выполните в каждом:

```powershell
$py = ".\.venv\Scripts\python.exe"
$profileArgs = @("--env-file", "runs/telegram-smoke.env", "--owner", "telegram-smoke")
```

## Терминал 1 — Telegram через polling

При первой настройке получите одноразовую ссылку (действует десять минут), затем запустите polling. Для уже привязанного владельца достаточно второй команды. Для одного токена запускайте один процесс polling.

```powershell
& $py -m assistant_lab.channels.telegram @profileArgs pair
& $py -m assistant_lab.channels.telegram @profileArgs poll
```

Откройте ссылку в Telegram и нажмите **Start**. Список команд от бота подтверждает привязку. Polling работает через исходящее соединение с Telegram.

## Терминал 2 — тестовый worker

```powershell
& $py -m assistant_lab.application_cli @profileArgs worker --smoke --loop
```

Worker читает очередь владельца и отвечает «Получено (тест без LLM).». Если worker и polling уже работают в фоне, переходите сразу к чату.

## Терминал 3 — интерактивный чат

```powershell
$session = & $py -m assistant_lab.application_cli @profileArgs session-new | ConvertFrom-Json
& $py -m assistant_lab.application_cli @profileArgs chat $session.id
```

1. Введите **Проверка из CLI** и нажмите Enter. В Telegram появится тема с тихой карточкой вопроса и ответом worker.
2. Напишите **Проверка из Telegram** в этой теме. В открытом терминале появятся вопрос и ответ. Для нового разговора итог — четыре реплики в общей истории. Оба направления проверены с тестовым worker.
3. Введите `/exit` для выхода из CLI. Чтобы вернуться к существующему разговору, возьмите его ID командой `/where` в теме и передайте в `chat` вместо `$session.id`.

В боте `/chats` показывает кнопки перехода, `/chats ID` привязывает существующий разговор или восстанавливает удалённую тему. В CLI команда `history ID --follow` открывает просмотр. Чтобы проверить расход, выполните `tasks`, затем `usage ID_ЗАДАЧИ` с тем же профилем. Для тестового worker ожидается `[]`.

Ctrl+C в терминалах worker и polling останавливает соответствующий процесс. Тестовый контейнер можно остановить через `docker stop assistant-telegram-smoke-db`. История сохранится.

## Вариант с webhook

Для входящих HTTPS-запросов используйте тот же профиль и worker. После остановки polling запустите временный туннель в отдельном окне:

```powershell
cloudflared tunnel --url http://127.0.0.1:8765
```

Затем запустите обработчик с выданным адресом:

```powershell
& $py -m assistant_lab.channels.telegram @profileArgs serve --public-url https://ИМЯ.trycloudflare.com
```

Команда `check` показывает адрес webhook и число ожидающих обновлений. После проверки остановите обработчик через Ctrl+C, выполните `& $py -m assistant_lab.channels.telegram stop` и закройте туннель.
