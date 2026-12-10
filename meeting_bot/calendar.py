"""Локальный импорт отдельных подтверждённых VEVENT из календаря тестового проекта."""

import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .queue import enqueue, meeting_url, now


def parse_ics(text):
    fields = None
    depth = 0
    for line in re.sub(r"\r?\n[ \t]","",text).splitlines():
        if line == "BEGIN:VEVENT":
            fields = {}
            depth = 0
        elif line == "END:VEVENT" and fields is not None:
            yield fields
            fields = None
        elif fields is not None:
            if line.startswith("BEGIN:"):
                depth += 1
            elif line.startswith("END:"):
                depth -= 1
            elif depth == 0 and ":" in line:
                key, value = line.split(":",1)
                name = key.split(";")[0].upper()
                if name in fields:
                    raise ValueError(f"Дублирующееся поле календаря {name}.")
                if name in {"UID","DTSTART","URL","DESCRIPTION","LOCATION","STATUS","RRULE","RECURRENCE-ID","RDATE","EXDATE"}:
                    fields[name] = (key,value)
    if fields is not None:
        raise ValueError("Файл iCalendar оборван.")


def import_calendar(data_root, path, *, project, actor, notified):
    raw = Path(path).read_bytes()
    if len(raw)>1_000_000:
        raise ValueError("Файл календаря превышает 1 МБ.")
    jobs = []
    for event in parse_ics(raw.decode("utf-8-sig")):
        val = lambda name: event.get(name,("",""))[1]
        if val("STATUS").upper() == "CANCELLED":
            continue
        if any(key in event for key in ("RRULE","RECURRENCE-ID","RDATE","EXDATE")):
            raise ValueError("Для повторяющейся встречи экспортируйте отдельное вхождение.")
        values = " ".join(val(key) for key in ("URL","LOCATION","DESCRIPTION"))
        matches = re.findall(r"https://(?:telemost\.yandex\.(?:ru|com)|telemost\.360\.yandex\.ru)"
                             r"(?::443)?/j/[0-9]{6,32}/?(?=[\s\\,;?#]|$)",values,re.I)
        links = {meeting_url(link) for link in matches}
        if not links:
            continue
        if len(links)!=1 or not val("UID") or "DTSTART" not in event:
            raise ValueError("Событие должно содержать UID, DTSTART и одну прямую ссылку.")
        key, value = event["DTSTART"]
        if value.endswith("Z"):
            date = datetime.strptime(value,"%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        else:
            match = re.search(r'(?:^|;)TZID="?([^";]+)"?(?:;|$)', key)
            if not match:
                raise ValueError("Для даты встречи укажите TZID или UTC.")
            date = datetime.strptime(value,"%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(match[1]))
        if date >= now():
            jobs.append((date, val("UID"), links.pop()))
    # Вызывающий выбрал конкретный тестовый календарь и подтвердил уведомление.
    return [enqueue(data_root,actor=actor,project=project,url=url,notified=notified,
                    start_at=date,event_id="ics:"+uid) for date,uid,url in jobs]
