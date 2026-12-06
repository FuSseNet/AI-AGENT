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
        _definition("intime_lookup", "Справочники расписания ТГУ. Для поиска группы сначала найди факультет.",
                    {"kind": {"type": "string", "enum": list(DIRECTORIES)},
                     "faculty_id": {"type": "string", "description": "Обязателен для groups"},
                     "search": {"type": "string", "description": "Часть имени, номера группы или ФИО"},
                     "offset": {"type": "integer", "minimum": 0}}, ["kind"]),
        _definition("intime_schedule", "Расписание ТГУ по ID группы, преподавателя или аудитории. "
                    "ID аудитории можно получить из занятия. Время томское.",
                    {"kind": {"type": "string", "enum": list(SUBJECTS)}, "id": {"type": "string"},
                     "date_from": {"type": "string", "description": "YYYY-MM-DD, по умолчанию сегодня"},
                     "date_to": {"type": "string", "description": "Включительно, по умолчанию 7 дней от начала. Максимум 7 дней за вызов."}},
                    ["kind", "id"]),
    ]

    def __init__(self, budget=None):
        self.budget = budget

    def _get(self, path):
        timeout = min(15, self.budget.remaining_seconds()) if self.budget else 15
        with urlopen(BASE + path, timeout=timeout) as response:
            data = response.read(4_000_001)
        if len(data) > 4_000_000:
            raise ValueError("Oversized InTime response")
        return json.loads(data)

    def execute(self, name, arguments):
        if name not in {"intime_lookup", "intime_schedule"}:
            return {"ok": False, "error": "unknown_tool"}
        try:
            kind = arguments["kind"]
            if name == "intime_lookup":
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
                start = (_day(arguments["date_from"]) if "date_from" in arguments
                         else datetime.now(ZoneInfo("Asia/Tomsk")).date())
                end = _day(arguments["date_to"]) if "date_to" in arguments else start + timedelta(days=6)
                if not 0 <= (end - start).days <= 6:
                    raise ValueError
                path = f"schedule/{kind}?" + urlencode({"id": identifier, "dateFrom": start, "dateTo": end})
        except (ValueError, TypeError, KeyError, OverflowError):
            return {"ok": False, "error": "invalid_arguments"}

        try:
            payload = self._get(path)
            if name == "intime_schedule":
                return _schedule(payload)
            if not isinstance(payload, list):
                raise ValueError
            items = []
            for row in payload:
                label = row["fullName"] if kind == "professors" else row["name"]
                if query.strip().casefold() in label.casefold():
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
