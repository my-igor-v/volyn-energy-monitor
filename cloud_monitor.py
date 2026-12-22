
import os
import json
import hashlib
import re
import requests
import time

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from io import BytesIO

from recognize_schedule import DEFAULT_QUEUE, SUPPORTED_QUEUES, ScheduleImage, validate_schedule


URL = "https://volyn-energy-monitor.mykh-ihor.workers.dev"

API_KEY = os.environ.get("MONITOR_API_KEY", "").strip()
KYIV = ZoneInfo("Europe/Kyiv")

ARCHIVE = Path("archive")
IMAGES = ARCHIVE / "images"

STATE_FILE = ARCHIVE / "state.json"
LOG_FILE = ARCHIVE / "monitor.log"

SCHEDULES_FILE = ARCHIVE / "schedules.json"
SCHEDULES_LOG = ARCHIVE / "schedules.log"
HEALTH_FILE = ARCHIVE / "health.json"

# Ввімкнути лише ПІСЛЯ переходу основного бота на health.json.
HEALTH_V2 = os.environ.get("MONITOR_HEALTH_V2", "").lower() == "true"
FIRST_ALERT_SECONDS = 10 * 60
MIDNIGHT_DATE_GRACE_MINUTES = 30
REPEAT_ALERT_SECONDS = 60 * 60
# Групи перевіряються послідовно; вирівнюємо лише близькі моменти
# спільного сповіщення, не надсилаючи його раніше за поріг.
ALERT_GROUP_WINDOW_SECONDS = 120
SCHEMA_VERSION = 1
HEARTBEAT_SECONDS = 4 * 60
IMAGE_RETENTION_DAYS = 14
ARCHIVE_IMAGE_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_(?:today|tomorrow)\.png")

# 3.1 залишається сумісною з наявним ботом.
# Інші групи мають окремі JSON-файли в archive/groups/<група>/.
ACTIVE_QUEUES = (DEFAULT_QUEUE, "5.1")

IMAGES.mkdir(parents=True, exist_ok=True)

HEADERS = {
    "X-API-Key": API_KEY
}


def log(message, target=LOG_FILE):
    now = datetime.now(KYIV)
    line = f"[{now:%Y-%m-%d %H:%M:%S}] {message}"

    print(line, flush=True)

    with target.open("a", encoding="utf-8") as file:
        file.write(line + "\n")


def load_json(path):
    if path.exists():
        return json.loads(
            path.read_text(encoding="utf-8")
        )

    return {}


def save_json(path, data):
    temporary = path.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary.replace(path)



def cleanup_old_images(now):
    """Один раз на локальну добу, лише оригінальні PNG нашого формату."""
    local_now = now.astimezone(KYIV)
    today = local_now.date().isoformat()
    marker = ARCHIVE / "image_cleanup.json"
    # Не переходити за символічними посиланнями і не чіпати інші каталоги.
    if (ARCHIVE.is_symlink() or IMAGES.is_symlink() or marker.is_symlink()
            or marker.with_suffix(".tmp").is_symlink()):
        raise RuntimeError("Нестандартний шлях архіву зображень")
    if not IMAGES.is_dir():
        return 0

    previous = load_json(marker)
    if isinstance(previous, dict) and previous.get("last_cleanup_date") == today:
        return 0

    # Git checkout встановлює новий mtime старим файлам. Використовуємо
    # саме дату/час отримання зі сформованої монітором назви PNG.
    cutoff = local_now - timedelta(days=IMAGE_RETENTION_DAYS)
    deleted = 0
    for path in IMAGES.iterdir():
        match = ARCHIVE_IMAGE_PATTERN.fullmatch(path.name)
        if match is None or path.is_symlink() or not path.is_file():
            continue
        try:
            created = datetime.strptime(match.group(1), "%Y-%m-%d_%H-%M-%S").replace(tzinfo=KYIV)
        except ValueError:
            # Невалідні або сторонні назви не видаляємо.
            continue
        if created < cutoff:
            path.unlink()
            deleted += 1

    # Позначаємо очищення лише після успішного завершення. Не видаляємо
    # зображення з Git-історії, JSON, журнали чи опубліковані Viber JPEG.
    save_json(marker, {
        "last_cleanup_date": today,
        "retention_days": IMAGE_RETENTION_DAYS,
        "deleted": deleted,
    })
    print(f"Архів PNG | Очищення: видалено {deleted} файлів старше {IMAGE_RETENTION_DAYS} днів", flush=True)
    return deleted



def fetch_image(day):
    delays = (0, 3, 5)

    for attempt, delay in enumerate(delays, start=1):
        if delay:
            time.sleep(delay)

        try:
            response = requests.get(
                URL,
                params={
                    "day": day,
                    "type": "image"
                },
                headers=HEADERS,
                timeout=20,
                allow_redirects=False
            )

            if response.status_code not in (200, 204):
                raise RuntimeError(
                    f"HTTP {response.status_code}: "
                    f"{response.text[:300]}"
                )

            if response.status_code == 200:
                if not response.content.startswith(
                    b"\x89PNG\r\n\x1a\n"
                ):
                    raise ValueError("Некоректний PNG")

            return response

        except Exception as error:
            print(
                f"{day.upper()} | "
                f"Спроба {attempt}/3 | {clean_error(error)}",
                flush=True
            )

            if attempt == len(delays):
                raise


class SharedSource:
    """Завантажити та прочитати одне зображення для всіх груп."""

    def __init__(self, day):
        self.day = day
        self.response = None
        self.received = None
        self.error = None
        self._image = None

    def get(self):
        if self.error is not None:
            raise self.error
        if self.response is None:
            try:
                self.response = fetch_image(self.day)
                self.received = datetime.now(KYIV)
            except Exception as error:
                self.error = error
                raise
        return self.response, self.received

    def image(self):
        if self._image is None:
            response, _ = self.get()
            self._image = ScheduleImage(response.content)
        return self._image


def group_paths(queue):
    if queue not in SUPPORTED_QUEUES:
        raise ValueError(f"Невідома група: {queue}")
    if queue == DEFAULT_QUEUE:
        return STATE_FILE, SCHEDULES_FILE, HEALTH_FILE, SCHEDULES_LOG
    root = ARCHIVE / "groups" / queue
    return (
        root / "state.json", root / "schedules.json",
        root / "health.json", root / "schedules.log"
    )


def process_schedule(
    content, day, received, history, queue=DEFAULT_QUEUE, source=None
):
    result = validate_schedule(
        source.image() if source is not None else BytesIO(content),
        received,
        day,
        history,
        queue=queue
    )
    schedule_log = group_paths(queue)[3]

    status = result["status"]

    if status == "rejected":
        log(
            f"{day.upper()} | {queue} | ВІДХИЛЕНО | "
            f"{result['reason']}",
            schedule_log
        )

        raise RuntimeError(f"Графік відхилено: {result['reason']}")

    if status == "unchanged":
        print(
            f"{day.upper()} | {queue} | "
            f"{result['reason']}",
            flush=True
        )

        return

    if status != "accepted":
        raise ValueError(f"Невідомий статус розпізнавання: {status}")
    data = result.get("data")
    expected = (received.date() + timedelta(days=int(day == "tomorrow"))).isoformat()
    if not isinstance(data, dict) or data.get("date") != expected:
        raise ValueError("Розпізнана дата не відповідає запитаній добі")

    validate_record(data, expected, queue)

    intervals = (
        ", ".join(data["intervals"])
        or "Без відключень"
    )

    if result["changed"]:
        event = "ЗМІНА ГРАФІКА"
    else:
        event = "ОНОВЛЕННЯ БЕЗ ЗМІНИ ІНТЕРВАЛІВ"

    log(
        f"{day.upper()} | {queue} | {event} | "
        f"Дата: {data['date']} | "
        f"Оновлено: {data['updated']} | "
        f"{intervals} | "
        f"Загалом: {data['off_minutes']} хв",
        schedule_log
    )

    history[data["date"]] = data


def validate_record(data, date, queue=DEFAULT_QUEUE):
    if (
        not isinstance(data, dict)
        or data.get("date") != date
        or not isinstance(data.get("updated"), str)
        or not data["updated"]
        or not isinstance(data.get("intervals"), list)
        or data.get("queue") != queue
        or not isinstance(data.get("slots"), list)
        or len(data["slots"]) != 48
        or any(type(slot) is not int or slot not in (0, 1) for slot in data["slots"])
        or type(data.get("off_minutes")) is not int
        or data["off_minutes"] != sum(data["slots"]) * 30
    ):
        raise ValueError("Немає перевіреного графіка для очікуваної дати")
    updated = datetime.fromisoformat(data["updated"])
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=KYIV)
    if updated > datetime.now(KYIV):
        raise ValueError("Час оновлення в майбутньому")
    return data


def verified_schedule(history, date, queue=DEFAULT_QUEUE):
    return validate_record(history.get(date), date, queue)


def check_schedule(day, state, history, run_date, queue=DEFAULT_QUEUE, source=None):
    source = source if source is not None else SharedSource(day)
    response, received = source.get()
    if received.date() != run_date:
        raise RuntimeError("Під час перевірки змінилась доба")

    date = (run_date + timedelta(days=int(day == "tomorrow"))).isoformat()

    if response.status_code == 204:
        current = {"available": False}

        if state.get(day) != current:
            log(f"{day.upper()} | {queue} | Графік відсутній")
            state[day] = current
        else:
            print(f"{day.upper()} | {queue} | Без змін")

        return "absent", received, None

    content = response.content

    if not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Отриманий файл не є PNG")

    checksum = hashlib.sha256(content).hexdigest()

    source_date = response.headers.get("X-Source-Date")
    source_path = response.headers.get("X-Source-Path")

    current = {
        "available": True,
        "sha256": checksum,
        "source_date": source_date,
        "source_path": source_path
    }

    previous = state.get(day, {})

    raw_previous = {
        key: value
        for key, value in previous.items()
        if key != "recognition"
    }

    # PNG зберігаємо тільки для основної групи; дані зображення спільні.
    if queue == DEFAULT_QUEUE and raw_previous != current:

        if previous.get("sha256") != checksum:
            filename = IMAGES / (
                f"{received:%Y-%m-%d_%H-%M-%S}_{day}.png"
            )

            filename.write_bytes(content)

            log(
                f"{day.upper()} | ЗМІНА ЗОБРАЖЕННЯ | "
                f"Дата джерела: {source_date} | "
                f"Файл джерела: {source_path} | "
                f"SHA-256: {checksum} | "
                f"Збережено: {filename}"
            )

        else:
            log(
                f"{day.upper()} | ЗМІНА МЕТАДАНИХ | "
                f"Дата джерела: {source_date} | "
                f"Файл джерела: {source_path}"
            )

    # Окремо зберігаємо стан розпізнавання.
    # Це дозволяє повторити OCR після помилки.
    recognition = {
        "sha256": checksum,
        "day": day,
        "checked_date": received.date().isoformat(),
        # Старий кеш OCR міг позначати відхилене зображення як перевірене.
        "version": 2
    }

    if queue != DEFAULT_QUEUE:
        recognition["queue"] = queue

    state[day] = current

    if previous.get("recognition") == recognition:
        data = verified_schedule(history, date, queue)
        state[day]["recognition"] = recognition

        print(
            f"{day.upper()} | {queue} | Без змін",
            flush=True
        )

        return "verified", received, data

    process_schedule(
        content,
        day,
        received,
        history,
        queue=queue,
        source=source
    )

    data = verified_schedule(history, date, queue)
    state[day]["recognition"] = recognition
    return "verified", received, data


def timestamp(now):
    return now.isoformat()


def elapsed_seconds(value, now):
    if not isinstance(value, str):
        return None
    try:
        previous = datetime.fromisoformat(value)
        if previous.tzinfo is None:
            return None
        age = (now - previous).total_seconds()
        return age if age >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def clean_error(error):
    # Не записуємо ключі доступу в публічний архів чи в сповіщення.
    message = str(error)
    for key in (API_KEY, os.environ.get("MONITOR_ALERT_BOT_TOKEN", "")):
        if key:
            message = message.replace(key, "[приховано]")
    return " ".join(message.split())[:500] or type(error).__name__


def record_result(previous, status, checked_at, data=None, error=None):
    previous = previous if isinstance(previous, dict) else {}
    result = dict(previous)
    result["status"] = status
    result["checked_at"] = timestamp(checked_at)
    result.pop("schedule", None)

    if status == "error":
        result["error"] = clean_error(error)
        if previous.get("status") != "error" or elapsed_seconds(
            previous.get("failure_since"), checked_at
        ) is None:
            result["failure_since"] = timestamp(checked_at)
            result.pop("last_alert_at", None)
        return result

    if status not in ("verified", "absent"):
        raise ValueError("Невідомий статус перевірки")
    if status == "verified":
        result["schedule"] = data
    if previous.get("status") == "error" and previous.get("last_alert_at"):
        result["pending_recovery_at"] = timestamp(checked_at)
    result["last_success_at"] = timestamp(checked_at)
    for key in ("error", "failure_since", "last_alert_at"):
        result.pop(key, None)
    return result


def is_midnight_date_delay(date, status, now):
    """Відкласти лише перше сповіщення про затримку зміни дати."""
    local_now = now.astimezone(KYIV)
    if local_now.hour != 0 or local_now.minute >= MIDNIGHT_DATE_GRACE_MINUTES:
        return False
    if status.get("last_alert_at"):
        return False

    today = local_now.date()
    # Не пригнічувати інциденти, які почалися до опівночі.
    since = elapsed_seconds(status.get("failure_since"), now)
    seconds_since_midnight = (
        local_now.minute * 60 + local_now.second
        + local_now.microsecond / 1_000_000
    )
    if since is None or since > seconds_since_midnight:
        return False

    for expected in (today, today + timedelta(days=1)):
        if date == expected.isoformat():
            yesterday = expected - timedelta(days=1)
            return status.get("error") == (
                f"Графік відхилено: Неправильна дата: {yesterday.isoformat()}, "
                f"очікується {expected.isoformat()}"
            )
    return False


def collect_alerts(days, now):
    alerts = []
    for date, status in sorted(days.items()):
        if status.get("status") == "error":
            duration = elapsed_seconds(status.get("failure_since"), now)
            if duration is None or duration < FIRST_ALERT_SECONDS:
                continue
            if is_midnight_date_delay(date, status, now):
                continue
            last_alert = status.get("last_alert_at")
            since_alert = elapsed_seconds(last_alert, now)
            if last_alert and since_alert is not None and since_alert < REPEAT_ALERT_SECONDS:
                continue
            alerts.append((date, "failure", int(duration // 60)))
        elif status.get("pending_recovery_at"):
            alerts.append((date, "recovery", None))
    return alerts


def collect_group_alerts(snapshots, now):
    """Пороги, історія та нічний захист залишаються окремими для кожної дати/групи."""
    due = [
        (queue, date, kind, duration)
        for queue, snapshot in snapshots.items()
        for date, kind, duration in collect_alerts(snapshot["days"], now)
    ]
    due_keys = {(queue, date, kind) for queue, date, kind, _ in due}

    def seconds_until_failure_alert(state):
        failure_age = elapsed_seconds(state.get("failure_since"), now)
        if failure_age is None:
            return None
        remaining = FIRST_ALERT_SECONDS - failure_age
        last_age = elapsed_seconds(state.get("last_alert_at"), now)
        if last_age is not None:
            remaining = max(remaining, REPEAT_ALERT_SECONDS - last_age)
        return remaining

    result = []
    for event in due:
        queue, date, kind, duration = event
        state = snapshots[queue]["days"][date]
        defer = False
        if kind == "failure":
            # При спільному збої дві групи можуть досягнути порога
            # через кілька секунд одна після одної. Дочекаємося сусідньої
            # перевірки, якщо обидва таймери майже збігаються.
            own_remaining = seconds_until_failure_alert(state)
            for other, snapshot in snapshots.items():
                if other == queue or (other, date, kind) in due_keys:
                    continue
                peer = snapshot["days"].get(date, {})
                if (
                    peer.get("status") != "error"
                    or peer.get("error") != state.get("error")
                    or bool(peer.get("last_alert_at")) != bool(state.get("last_alert_at"))
                    or is_midnight_date_delay(date, peer, now)
                ):
                    continue
                peer_remaining = seconds_until_failure_alert(peer)
                if (
                    own_remaining is not None and peer_remaining is not None
                    and 0 < peer_remaining
                    and peer_remaining - own_remaining <= ALERT_GROUP_WINDOW_SECONDS
                ):
                    defer = True
                    break
        if not defer:
            result.append(event)
    return result


def group_alert_message(snapshots, alerts):
    # Одна подія для кількох груп, якщо дата, тип і причина (або
    # результат відновлення) збігаються. Різні причини не об'єднуємо.
    blocks = {}
    queues = []
    for queue, date, kind, duration in alerts:
        state = snapshots[queue]["days"][date]
        detail = (
            state.get("error", "Причина невідома") if kind == "failure"
            else state["status"]
        )
        blocks.setdefault((date, kind, detail), []).append(
            (queue, duration, bool(state.get("last_alert_at")))
        )
        if queue not in queues:
            queues.append(queue)

    queues.sort()
    heading = " / ".join(queues)
    lines = [f"⚙️ Службове сповіщення | Світло Волинь {heading}"]
    for (date, kind, detail), affected in sorted(blocks.items()):
        affected.sort()
        formatted = datetime.fromisoformat(date).strftime("%d.%m.%Y")
        names = [queue for queue, _, _ in affected]
        # Для одиночної групи зберігаємо звичний заголовок;
        # у спільному повідомленні кожен блок називає свої групи.
        group_label = ""
        if len(queues) > 1:
            label = "Групи" if len(names) > 1 else "Група"
            group_label = f" | {label} {', '.join(names)}"
        if kind == "failure":
            title = "Збій триває" if all(sent for _, _, sent in affected) else "Збій монітора"
            durations = [duration for _, duration, _ in affected]
            minimum, maximum = min(durations), max(durations)
            duration_label = str(minimum) if minimum == maximum else f"{minimum}–{maximum}"
            lines.append(
                f"⚠️ {title}{group_label} | {formatted} | {duration_label} хв\n"
                f"{detail}\n"
                "Непідтверджений графік заблоковано."
            )
        else:
            details = (
                "Графік підтверджено." if detail == "verified"
                else "Джерело відповідає, графік відсутній."
            )
            lines.append(f"✅ Роботу відновлено{group_label} | {formatted}\n{details}")
    return "\n\n".join(lines)


def alert_message(days, alerts, queue=DEFAULT_QUEUE):
    # Сумісність з одиночним режимом та попередніми перевірками.
    return group_alert_message({queue: {"days": days}},
                               [(queue, date, kind, duration) for date, kind, duration in alerts])


def alert_config():
    token = os.environ.get("MONITOR_ALERT_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("MONITOR_ALERT_CHAT_ID", "").strip()
    digits = chat_id.removeprefix("-")
    if not token or not digits.isascii() or not digits.isdecimal():
        raise RuntimeError("Не задано секрети службових сповіщень")
    if int(chat_id) <= 0:
        raise RuntimeError("Для службових сповіщень потрібен ID особистого чату (додатне число)")
    return token, chat_id


def send_alert(message, token, chat_id):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=15,
            allow_redirects=False
        )
        if response.status_code != 200 or response.json().get("ok") is not True:
            raise RuntimeError("Telegram не підтвердив надсилання")
    except Exception:
        # Виняток requests може містити URL з токеном; не друкуємо його.
        raise RuntimeError("Не вдалося надіслати службове сповіщення через Telegram") from None


def deliver_group_alerts(snapshots, now, config):
    alerts = collect_group_alerts(snapshots, now)
    if not alerts:
        return set()
    # Одна відправка для всіх подій цього запуску. Відмітки про
    # доставку ставимо лише після підтвердження від Telegram.
    send_alert(group_alert_message(snapshots, alerts), *config)
    changed = set()
    for queue, date, kind, _ in alerts:
        state = snapshots[queue]["days"][date]
        if kind == "failure":
            state["last_alert_at"] = timestamp(now)
        else:
            state.pop("pending_recovery_at", None)
        changed.add(queue)
    print("Службове сповіщення надіслано", flush=True)
    return changed


def deliver_alerts(days, now, config, queue=DEFAULT_QUEUE):
    return deliver_group_alerts({queue: {"days": days}}, now, config)


def should_write_health(previous, snapshot, now):
    if not previous or set(previous.get("days", {})) != set(snapshot["days"]):
        return True
    for date, current in snapshot["days"].items():
        old = previous["days"][date]
        if not isinstance(old, dict) or current.get("status") == "error":
            return True
        ignored = ("checked_at", "last_success_at")
        if (
            {k: v for k, v in old.items() if k not in ignored}
            != {k: v for k, v in current.items() if k not in ignored}
        ):
            return True
        age = elapsed_seconds(old.get("checked_at"), now)
        if age is None or age >= HEARTBEAT_SECONDS:
            return True
    return False


def run_group(queue, started, sources):
    state_file, schedules_file, health_file, _ = group_paths(queue)
    health_file.parent.mkdir(parents=True, exist_ok=True)
    state = load_json(state_file)
    history = load_json(schedules_file)
    health = load_json(health_file)
    if health and health.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Невідома версія health.json")
    previous_days = health.get("days", {})
    if not isinstance(previous_days, dict):
        raise ValueError("Некоректний стан монітора")

    days = {}
    errors = 0
    internal_errors = 0
    print(f"Група {queue}", flush=True)

    for day, offset in (("today", 0), ("tomorrow", 1)):
        date = (started.date() + timedelta(days=offset)).isoformat()
        previous = previous_days.get(date, {})
        try:
            status, received, data = check_schedule(
                day, state, history, started.date(),
                queue=queue, source=sources[day]
            )
            days[date] = record_result(previous, status, received, data)
        except Exception as error:
            message = clean_error(error)
            log(f"{day.upper()} | {queue} | ПОМИЛКА: {message}")
            days[date] = record_result(
                previous, "error", datetime.now(KYIV), error=message
            )
            errors += 1
            if not isinstance(error, (requests.RequestException, RuntimeError, ValueError)):
                internal_errors += 1
        days[date]["previously_available"] = date in history

    save_json(schedules_file, history)
    save_json(state_file, state)
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": timestamp(datetime.now(KYIV)),
        "days": days
    }
    if should_write_health(health, snapshot, datetime.now(KYIV)):
        save_json(health_file, snapshot)

    # Повертаємо свіжий знімок навіть якщо heartbeat ще не потребує запису.
    # Стан джерела вже збережено, тому помилка відправки не блокує графіки.
    return errors, internal_errors, snapshot


def main():
    if not API_KEY:
        raise RuntimeError("Не задано MONITOR_API_KEY")
    if not ACTIVE_QUEUES or ACTIVE_QUEUES[0] != DEFAULT_QUEUE:
        raise ValueError("Основна група повинна бути першою у списку")
    if len(set(ACTIVE_QUEUES)) != len(ACTIVE_QUEUES):
        raise ValueError("Дублікати груп у конфігурації")
    for queue in ACTIVE_QUEUES:
        group_paths(queue)

    started = datetime.now(KYIV)
    print("Початок перевірки:", started.isoformat())
    sources = {day: SharedSource(day) for day in ("today", "tomorrow")}
    errors = 0
    internal_errors = 0
    snapshots = {}
    for queue in ACTIVE_QUEUES:
        try:
            group_errors, group_internal, snapshot = run_group(queue, started, sources)
            snapshots[queue] = snapshot
            errors += group_errors
            internal_errors += group_internal
        except Exception as error:
            # Несправність окремої групи не блокує інші групи.
            print(f"Група {queue} | ПОМИЛКА: {clean_error(error)}", flush=True)
            internal_errors += 1

    if HEALTH_V2 and snapshots:
        try:
            changed = deliver_group_alerts(snapshots, datetime.now(KYIV), alert_config())
        except Exception as error:
            print(f"Службові сповіщення | ПОМИЛКА: {clean_error(error)}", flush=True)
            internal_errors += 1
        else:
            # Кожен файл зберігається окремо. Помилка одного архіву не
            # заважає зберегти підтверджену доставку для іншої групи.
            for queue in sorted(changed):
                try:
                    save_json(group_paths(queue)[2], snapshots[queue])
                except Exception as error:
                    print(f"Група {queue} | ПОМИЛКА збереження сповіщення: {clean_error(error)}", flush=True)
                    internal_errors += 1

    # При звичайному запуску очищення не залежить від доступності
    # джерела або Telegram. Власна помилка очищення не блокує перевірку.
    try:
        cleanup_old_images(datetime.now(KYIV))
    except Exception as error:
        print(f"Архів PNG | ПОПЕРЕДЖЕННЯ: {clean_error(error)}", flush=True)

    if not HEALTH_V2:
        print("Перехідний режим: статус запуску зберігає попередню поведінку")
    print("Перевірку завершено")
    if internal_errors or (errors and not HEALTH_V2):
        raise SystemExit(1)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("normal", "test-alert"), default="normal")
    args = parser.parse_args()
    if args.mode == "test-alert":
        send_alert(
            "✅ Тест службових сповіщень | Світло Волинь " + " / ".join(ACTIVE_QUEUES),
            *alert_config()
        )
        print("Тестове службове сповіщення надіслано")
    else:
        main()
