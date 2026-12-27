"""Single-writer local checkpoint for the standalone emergency cycle."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import emergency_history as history
from emergency_links import canonical


class LostHistory(ValueError):
    pass


class Conflict(RuntimeError):
    pass


FILES = ("HEAD.json", "state.json", "backup.json", "faults.json")


def check_folder(folder):
    for p in (folder.absolute(), *folder.absolute().parents):
        if p.is_symlink() or p.is_junction():
            raise Conflict("Небезпечний шлях")
    if folder.exists():
        for p in folder.iterdir():
            if (p.name not in (*FILES, ".writer.lock") or p.is_symlink()
                    or not p.is_file() or p.stat().st_nlink != 1):
                raise Conflict("Сторонній файл у сховищі")
        faults = folder / "faults.json"
        if faults.exists():
            events = json.loads(faults.read_bytes())
            if not isinstance(events, list) or len(events) > 30:
                raise ValueError("Некоректний журнал")
            for e in events:
                if (not isinstance(e, dict) or set(e) != {"at", "kind"}
                        or e["kind"] not in ("HISTORY_LOST", "SAVE_FAILED", "BUDGET")
                        or not isinstance(e["at"], str)
                        or history.stamp(datetime.fromisoformat(e["at"])) != e["at"]):
                    raise ValueError("Некоректна подія")


@contextmanager
def writer(folder):
    folder = Path(folder)
    check_folder(folder)
    folder.mkdir(parents=True, exist_ok=True)
    # The OS releases the lock even on process termination. Never unlink its inode.
    with (folder / ".writer.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Conflict("Інший записувач уже працює") from exc
        yield


def atomic(path, raw):
    tmp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        with tmp.open("xb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        if tmp.read_bytes() != raw:
            raise OSError("Неповний запис")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


HEALTH_KEYS = set("""
    planned queued first_attempt missed_slots finished requests phase last_attempt http error detail slot retry_after
    next_attempt incomplete last_success latest down_since recovered_at gap_at last_downtime_seconds
    window gap quiet failures condition articles article_meta article_outcomes downtime_seconds
""".split())
ERRORS = {"", "HTTP", "NETWORK", "STRUCTURE", "EMPTY", "WORKER", "BUDGET", "REGRESSED"}
ID = re.compile(r"(?:[0-9]{1,16}|[0-9a-f]{64})")
MARKERS = set("""заперечення волин гав аварій відключ введено скасовано знеструм віднов окрем громад район
частин приклад спрост нібито фейк селі локальн населений пункт міста аварійні відключення""".split())


def validate(state):
    if state["version"] != 1 or not isinstance(state["health"], dict):
        raise ValueError("Формат контрольної точки")
    if set(state) != {"version", "history", "health", "alerts", "journal"}:
        raise ValueError("Сторонні поля")
    history.validate(state["history"])
    for versions in state["history"]["records"].values():
        for row in versions:
            if set(row) != {"id","changed","received","message","hash","events","group","grouping"}:
                raise ValueError("Невідомі поля ревізії")
            for event in row["events"]:
                if (set(event) != {"category","region","scope","event_at","confidence","reason",
                                   "evidence","stale","quoted","extent"}
                        or not set(event["evidence"].split()) <= MARKERS):
                    raise ValueError("Некоректні докази")
            m = row["message"]
            if not ID.fullmatch(m["message_id"]) or (m["original_id"] and not ID.fullmatch(m["original_id"])):
                raise ValueError("Некоректний ID")
            if m["platform"] != "telegram" and m["url"] and (
                    m["url"] != canonical(m["publisher"], m["platform"], m["url"])):
                raise ValueError("Недовірена адреса")
            if (not re.fullmatch("[a-f0-9]{64}", m["text"]) or m["caption"] or m["title"]
                    or any(u and not re.fullmatch(r"https://t\.me/(?:energyofukraine|ukrenergo|volynskaoda|energy_volyn_official)/[0-9]{1,16}", u, re.I)
                           for u in (m["url"] if m["platform"] == "telegram" else "", m["original_url"]))):
                raise ValueError("Неочищене повідомлення")
    raw = serialize(state)
    if re.search(rb"(?i)authorization|bearer |gh[pousr]_|github_pat_|private key|password=|token=|cookie:|[0-9]{7,12}:[a-z0-9_-]{30,}", raw):
        raise ValueError("Підозрілі дані")
    if not isinstance(state["alerts"], dict) or not isinstance(state["journal"], list):
        raise ValueError("Формат журналу")
    for event in state["journal"]:
        if set(event) != {"at","kind","source","detail"} or event["detail"] != event["kind"]:
            raise ValueError("Сторонні поля журналу")
    for item in state["health"].values():
        if (set(item) - HEALTH_KEYS or item["error"] not in ERRORS
                or item["detail"] not in ERRORS | {"Отримана старіша версія вікна"}
                or item["phase"] not in {"NOT_STARTED","INTERRUPTED","COMPLETED"}
                or type(item["requests"]) is not int
                or item.get("slot") is not None and type(item["slot"]) is not int):
            raise ValueError("Небезпечна діагностика")
        if "article_meta" in item:
            meta = item["article_meta"]
            if (set(meta) != {"last", "until", "denied"} or type(meta["denied"]) is not int
                    or meta["denied"] not in (0, 1, 2)
                    or any(history.stamp(datetime.fromisoformat(meta[k])) != meta[k] for k in ("last", "until"))):
                raise ValueError("Article clock")
        for outcome, count in item.get("article_outcomes", {}).items():
            if (outcome not in {"USEFUL","NO_INFO","NETWORK","FORBIDDEN","RATE_LIMIT","PARSE",
                                "DEFERRED","COOLDOWN","DISALLOWED","HTTP"}
                    or type(count) is not int or count < 0):
                raise ValueError("Article result")
        if len(item.get("articles", {})) > 256:
            raise ValueError("Article cache")
        for key, success in item.get("articles", {}).items():
            if isinstance(success, list):
                outcome, at = success
                if outcome not in ("USEFUL", "NO_INFO") or history.stamp(datetime.fromisoformat(at)) != at:
                    raise ValueError("Некоректний кеш")
                success = outcome
            if not re.fullmatch("[a-f0-9]{64}", key) or (type(success) is not bool and success not in ("USEFUL","NO_INFO")):
                raise ValueError("Некоректна стаття")
        if item.get("retry_after") and item["next_attempt"] < item["retry_after"]:
            raise ValueError("Порушено Retry-After")
        if not all(ID.fullmatch(v) for v in item["window"]):
            raise ValueError("Небезпечний ID")
        if not isinstance(item["window"], list) or type(item["failures"]) is not int:
            raise ValueError("Формат джерела")
        for key in ("last_attempt", "next_attempt", "last_success", "down_since", "recovered_at"):
            if item[key] is not None:
                history.stamp(datetime.fromisoformat(item[key]))
        for key in ("gap", "quiet", "incomplete"):
            if type(item[key]) is not bool:
                raise ValueError("Некоректний індикатор доступності")


def read(folder, initialize=False):
    check_folder(folder)
    head = folder / "HEAD.json"
    paths = [folder / "state.json", folder / "backup.json"]
    if not head.exists():
        if initialize and not any(p.exists() for p in paths):
            return dict(version=1, history=history.initial(), health={}, alerts={}, journal=[]), None, False
        raise LostHistory("Немає HEAD.json. Потрібна перевірена копія або явна перша ініціалізація")
    try:
        obj = json.loads(head.read_bytes())
        if set(obj) != {"digest"}:
            raise ValueError
        expected = obj["digest"]
        if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
            raise ValueError
    except (ValueError, TypeError, KeyError) as exc:
        raise LostHistory("Пошкоджений HEAD.json") from exc
    valid = []
    for path in paths:
        try:
            state = json.loads(path.read_bytes())
            if history.digest(state) == expected:
                validate(state)
                valid.append(state)
        except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue
    if not valid:
        raise LostHistory("Немає копії, яка відповідає останньому HEAD.json")
    return valid[0], expected, len(valid) != 2


def save(folder, state, expected):
    validate(state)
    old, actual, damaged = read(folder, initialize=expected is None)
    if actual != expected or (actual and old["history"]["as_of"] > state["history"]["as_of"]):
        raise Conflict("Знімок застарів або історія змінилась")
    primary = folder / "state.json"
    backup = folder / "backup.json"
    if damaged:
        # Preserve a known good old copy until the commit point.
        atomic(backup, serialize(old))
    raw = serialize(state)
    atomic(primary, raw)
    atomic(folder / "HEAD.json", serialize({"digest": history.digest(state)}))
    atomic(backup, raw)


def serialize(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
