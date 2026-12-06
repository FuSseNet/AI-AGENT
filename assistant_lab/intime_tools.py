"""Read-only access to the public TSU InTime timetable."""
from datetime import date, datetime, timedelta
from http.client import HTTPException
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo


BASE = "https://intime.tsu.ru/api/web/v1/"
DIRECTORIES = ("faculties", "groups", "professors", "buildings")
SUBJECTS = ("group", "professor", "audience")
PAGE_SIZE = 30
DATE_FIELDS = {
    "date_from": {"type": "string", "description": "Первый день YYYY-MM-DD, по умолчанию сегодня в Томске."},
    "date_to": {"type": "string", "description": "Последний день включительно. Для одного дня укажи ту же дату. По умолчанию семь дней."},
}


def _words(value):
    return re.findall(r"[^\W_]+", value.casefold().replace("ё", "е"), re.UNICODE)


def _faculty_matches(query, name):
    words = _words(name)
    short = "".join(_words(query))
    aliases = {"".join(w[0] for w in words), "".join(w[0] for w in words if w != "и")}
    if "высшая ит школа" in " ".join(words):
        aliases.update(("hits", "хитс", "виш", "высшаяитшкола"))
    return short in aliases or (bool(short) and short in "".join(words))


def _period(arguments):
    start = (_day(arguments["date_from"]) if "date_from" in arguments
             else datetime.now(ZoneInfo("Asia/Tomsk")).date())
    end = _day(arguments["date_to"]) if "date_to" in arguments else start + timedelta(days=6)
    if not 0 <= (end - start).days <= 6:
        raise ValueError
    return {"dateFrom": start, "dateTo": end}


def _definition(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}}


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ValueError
    return value


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def _clock(seconds):
    # The API encodes times as seconds since UTC midnight. Tomsk uses UTC+7.
    minutes = (seconds // 60 + 7 * 60) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _schedule(payload):
    days = []
    for day in payload["grid"]:
        lessons = []
        for lesson in day["lessons"]:
            if lesson["type"] == "EMPTY":
                continue
            room = lesson.get("audience") or {}
            building = room.get("building") or {}
            lessons.append({
                "title": lesson.get("title"), "type": lesson.get("lessonType") or lesson["type"],
                "number": lesson.get("lessonNumber"),
                "start": _clock(lesson["starts"]), "end": _clock(lesson["ends"]),
                "groups": [group["name"] for group in lesson.get("groups") or []],
                "professor": (lesson.get("professor") or {}).get("fullName"),
                "audience": room.get("name"), "audience_id": room.get("id"),
                "building": building.get("name"), "address": building.get("address"),
            })
        days.append({"date": day["date"], "lessons": lessons})
    return {"ok": True, "timezone": "Asia/Tomsk", "days": days}


class IntimeTools:
    definitions = [
        _definition("intime_group_schedule", "Пары студенческой группы ТГУ по номеру или названию. "
                    "Сразу вызывай этот инструмент, даже если известен только номер. ID выясняется автоматически.",
                    {"group": {"type": "string", "description": "Номер или имя из запроса пользователя, например 972301."},
                     "faculty": {"type": "string", "description": "Необязательно. Название факультета или сокращение, например ХИТс."},
                     **DATE_FIELDS}, ["group"]),
        _definition("intime_lookup", "Просмотр справочников ТГУ. Для расписания группы по номеру используй intime_group_schedule. "
                    "Для преподавателя ищи kind=professors по фамилии, затем передай найденный id в intime_schedule.",
                    {"kind": {"type": "string", "enum": list(DIRECTORIES)},
                     "faculty_id": {"type": "string", "description": "Обязателен для groups"},
                     "search": {"type": "string", "description": "Часть имени, номера группы или ФИО"},
                     "offset": {"type": "integer", "minimum": 0}}, ["kind"]),
        _definition("intime_schedule", "Расписание ТГУ по ID группы, преподавателя или аудитории. "
                    "ID аудитории можно получить из занятия. Время томское.",
                    {"kind": {"type": "string", "enum": list(SUBJECTS)}, "id": {"type": "string"}, **DATE_FIELDS},
                    ["kind", "id"]),
    ]

    def __init__(self, budget=None):
        self.budget = budget
        self._directories = {}

    def _get(self, path):
        timeout = min(15, self.budget.remaining_seconds()) if self.budget else 15
        with urlopen(BASE + path, timeout=timeout) as response:
            data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("Oversized InTime response")
        return json.loads(data)

    def _directory(self, path):
        if path not in self._directories:
            rows = self._get(path)
            if not isinstance(rows, list):
                raise ValueError
            self._directories[path] = rows
        return self._directories[path]

    def _group_schedule(self, number, faculty, period):
        faculties = self._directory("faculties")
        if faculty:
            filtered = [f for f in faculties if _faculty_matches(faculty, f["name"])]
            if filtered:
                faculties = filtered
        exact, partial = {}, {}
        for unit in faculties:
            for group in self._directory(f"faculties/{_identifier(unit['id'])}/groups"):
                label = "".join(_words(group["name"]))
                if number in label:
                    matches = exact if number == label else partial
                    matches[group["id"]] = {"group": group["name"], "faculty": unit["name"]}
        if len(exact) == 1:
            identifier, match = next(iter(exact.items()))
            params = urlencode({"id": _identifier(identifier), **period})
            return {**_schedule(self._get("schedule/group?" + params)), **match}
        candidates = list((exact or partial).values())
        return {"ok": False, "error": "ambiguous_group" if candidates else "group_not_found",
                "candidates": candidates[:PAGE_SIZE],
                "hint": "Уточни название группы или факультета по вариантам." if candidates
                        else "Проверь написание номера группы. Если указан факультет, повтори поиск только по номеру."}

    def execute(self, name, arguments):
        if name not in {"intime_lookup", "intime_schedule", "intime_group_schedule"}:
            return {"ok": False, "error": "unknown_tool"}
        try:
            if not isinstance(arguments, dict):
                raise ValueError
            kind = arguments.get("kind")
            if name == "intime_group_schedule":
                if arguments.keys() - {"group", "faculty", *DATE_FIELDS}:
                    raise ValueError
                number = "".join(_words(arguments["group"]))
                faculty = arguments.get("faculty", "")
                if not number or not isinstance(faculty, str):
                    raise ValueError
                period = _period(arguments)
            elif name == "intime_lookup":
                if kind not in DIRECTORIES or arguments.keys() - {"kind", "faculty_id", "search", "offset"}:
                    raise ValueError
                path = kind
                if kind == "groups":
                    path = f"faculties/{_identifier(arguments['faculty_id'])}/groups"
                elif "faculty_id" in arguments:
                    raise ValueError
                query = arguments.get("search", "")
                offset = arguments.get("offset", 0)
                if not isinstance(query, str) or type(offset) is not int or offset < 0:
                    raise ValueError
            else:
                if kind not in SUBJECTS or arguments.keys() - {"kind", "id", "date_from", "date_to"}:
                    raise ValueError
                identifier = _identifier(arguments["id"])
                path = f"schedule/{kind}?" + urlencode({"id": identifier, **_period(arguments)})
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return {"ok": False, "error": "invalid_arguments"}

        try:
            if name == "intime_group_schedule":
                return self._group_schedule(number, faculty, period)
            if name == "intime_schedule":
                return _schedule(self._get(path))
            payload = self._directory(path)
            items = []
            for row in payload:
                label = row["fullName"] if kind == "professors" else row["name"]
                if query.strip().casefold() in label.casefold() or (kind == "faculties" and _faculty_matches(query, label)):
                    items.append({"id": row["id"], "name": label})
            next_offset = offset + PAGE_SIZE
            return {"ok": True, "items": items[offset:next_offset],
                    "next_offset": next_offset if next_offset < len(items) else None}
        except HTTPError as exc:
            return {"ok": False, "error": "intime_http_error", "status": exc.code}
        except (URLError, OSError, HTTPException):
            return {"ok": False, "error": "intime_unavailable"}
        except (ValueError, KeyError, AttributeError, TypeError):
            return {"ok": False, "error": "invalid_intime_response"}
