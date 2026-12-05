"""Telegram webhook administration and loopback server."""
import argparse
import asyncio
import hmac
import json
from pathlib import Path
import secrets
import sys
from urllib.parse import urlsplit

from ...config import ConfigError, load_env
from ...storage import PostgresStore, StorageError
from .channel import command_menu, issue_link, receive
from .lifecycle import panel_state


def webhook_app(store, owner, bot_id, secret, memory=False):
    from aiohttp import web
    async def handle(request):
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header.encode(), secret.encode()):
            raise web.HTTPForbidden()
        try:
            update = await request.json()
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                raise ValueError()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest()
        await asyncio.to_thread(receive, store, owner, bot_id, update, memory)
        return web.Response()
    app = web.Application(client_max_size=1024*1024)
    app.router.add_post("/telegram/webhook", handle)
    return app


async def run(args):
    token = load_env(Path(".env")).get("ASSISTANT_TELEGRAM_TOKEN")
    if not token:
        raise ConfigError("Заполните ASSISTANT_TELEGRAM_TOKEN в корневом .env.")
    from aiohttp import web
    from aiogram import Bot
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramUnauthorizedError
    from aiogram.types import BotCommand
    from aiogram.utils.token import TokenValidationError
    from .delivery import pump
    try:
        client = Bot(token)
    except TokenValidationError:
        raise ConfigError("Некорректный формат ASSISTANT_TELEGRAM_TOKEN. Проверьте токен из BotFather.") from None
    async with client as bot:
        if args.action == "stop":
            await bot.delete_webhook(drop_pending_updates=False)
            return
        try:
            me = await bot.get_me()
        except TelegramUnauthorizedError:
            raise ConfigError("Telegram отклонил токен. Проверьте действующий токен в BotFather.") from None
        except TelegramNetworkError:
            raise ConfigError("Не удалось подключиться к Telegram Bot API. Проверьте соединение.") from None
        if not me.has_topics_enabled:
            print("Включите темы личного чата в настройках бота в BotFather.", file=sys.stderr)
            return 2
        if args.action == "check":
            info = await bot.get_webhook_info()
            print(f"@{me.username}, topics=on, webhook={info.url}, pending={info.pending_update_count}")
            return
        values = load_env(args.env_file)
        store = PostgresStore(values.get("ASSISTANT_DATABASE_URL", ""))
        memory = bool(values.get("ASSISTANT_EMBEDDING_MODEL"))
        store.initialize_schema()
        with store.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(724816203)")
            conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        if args.action in {"panel", "connect", "halt-poll"}:
            state = panel_state(store, args.owner, me.id, me.username, args.conversation, args.action == "halt-poll")
            if state.get("conflict"):
                raise ConfigError("Бот или владелец уже привязан к другому профилю БД. Выберите тот же --owner.")
            if args.action == "connect":
                if (await bot.get_webhook_info()).url:
                    raise ConfigError("Включён webhook. Для перехода на polling сначала снимите его командой stop.")
                if not state["linked"]:
                    code = issue_link(store, args.owner, me.id)
                    if code:
                        state["pair_url"] = f"{state['url']}?start={code}"
            print(json.dumps(state))
            return
        if args.action == "pair":
            code = issue_link(store, args.owner, me.id)
            print(f"https://t.me/{me.username}?start={code}" if code else "Привязка уже существует или профиль занят.")
            return
        with store.connection() as conn:
            binding = conn.execute("SELECT 1 FROM assistant_lab.tg_owner WHERE owner_id=%s AND bot_id=%s",
                                   (args.owner, me.id)).fetchone()
            if not binding:
                print("Сначала выполните pair с тем же владельцем и токеном.", file=sys.stderr)
                return 2
        commands = [BotCommand(command=k, description=v) for k,v in command_menu(memory).items()]
        if args.action == "poll":
            with store.connection() as lease:
                lease.autocommit = True
                if not lease.execute("SELECT pg_try_advisory_lock(%s) AS ok", (-me.id,)).fetchone()["ok"]:
                    print("Polling уже запущен.", flush=True)
                    return
                lease.execute("UPDATE assistant_lab.tg_owner SET stop_poll=false WHERE owner_id=%s", (args.owner,))
                await bot.delete_webhook(drop_pending_updates=False)
                await bot.set_my_commands(commands)
                print("Polling запущен. Ctrl+C для остановки.", flush=True)
                async with asyncio.TaskGroup() as group:
                    sender = group.create_task(pump(store, bot, args.owner))
                    offset = None
                    while not lease.execute("SELECT stop_poll FROM assistant_lab.tg_owner WHERE owner_id=%s",
                                            (args.owner,)).fetchone()["stop_poll"]:
                        try:
                            updates = await bot.get_updates(offset=offset, timeout=5, allowed_updates=["message"])
                        except TelegramRetryAfter as error:
                            await asyncio.sleep(error.retry_after)
                            continue
                        except TelegramNetworkError:
                            await asyncio.sleep(2)
                            continue
                        for update in updates:
                            await asyncio.to_thread(receive, store, args.owner, me.id,
                                                    update.model_dump(by_alias=True, exclude_none=True), memory)
                            offset = update.update_id + 1
                    sender.cancel()
            return
        url = urlsplit(args.public_url)
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment or url.path not in ("", "/"):
            raise ConfigError("Для webhook укажите публичный HTTPS-адрес через --public-url.")
        secret = secrets.token_urlsafe(32)
        runner = web.AppRunner(webhook_app(store, args.owner, me.id, secret, memory), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", args.port).start()
            await bot.set_my_commands(commands)
            await bot.set_webhook(args.public_url.rstrip("/")+"/telegram/webhook", secret_token=secret,
                                  allowed_updates=["message"], max_connections=1, drop_pending_updates=False)
            print("Webhook зарегистрирован. Ctrl+C для остановки.", flush=True)
            await pump(store, bot, args.owner)
        finally:
            await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="local-owner")
    parser.add_argument("--env-file", type=Path, default=Path("deploy/assistant.env"))
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("pair", "check", "stop", "poll"):
        sub.add_parser(name)
    for name in ("panel", "connect", "halt-poll"):
        sub.add_parser(name).add_argument("--conversation")
    serve = sub.add_parser("serve")
    serve.add_argument("--public-url", required=True)
    serve.add_argument("--port", type=int, default=8765)
    try:
        return asyncio.run(run(parser.parse_args()))
    except KeyboardInterrupt:
        return 130
    except (ConfigError, StorageError) as error:
        print(f"Telegram: {error}", file=sys.stderr)
        return 2
    except ModuleNotFoundError:
        print('Telegram: установите зависимости командой python -m pip install -e ".[telegram]".', file=sys.stderr)
        return 2
    except Exception as error:
        print(f"Telegram: {type(error).__name__}. Проверьте профиль БД и доступ к API.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
