
import os
import json
import hashlib
import requests
import time

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from io import BytesIO

from recognize_schedule import validate_schedule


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
SCHEMA_VERSION = 1
HEARTBEAT_SECONDS = 4 * 60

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


def process_schedule(
    content, day, received, history
):
    result = validate_schedule(
        BytesIO(content),
        received,
        day,
        history
    )

    status = result["status"]

    if status == "rejected":
        log(
            f"{day.upper()} | ВІДХИЛЕНО | "
            f"{result['reason']}",
            SCHEDULES_LOG
        )

        raise RuntimeError(f"Графік відхилено: {result['reason']}")

    if status == "unchanged":
        print(
            f"{day.upper()} | 3.1 | "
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

    validate_record(data, expected)

    intervals = (
        ", ".join(data["intervals"])
        or "Без відключень"
    )

    if result["changed"]:
        event = "ЗМІНА ГРАФІКА"
    else:
        event = "ОНОВЛЕННЯ БЕЗ ЗМІНИ ІНТЕРВАЛІВ"

    log(
        f"{day.upper()} | 3.1 | {event} | "
        f"Дата: {data['date']} | "
        f"Оновлено: {data['updated']} | "
        f"{intervals} | "
        f"Загалом: {data['off_minutes']} хв",
        SCHEDULES_LOG
    )

    history[data["date"]] = data


def validate_record(data, date):
    if (
        not isinstance(data, dict)
        or data.get("date") != date
        or not isinstance(data.get("updated"), str)
        or not data["updated"]
        or not isinstance(data.get("intervals"), list)
        or data.get("queue") != "3.1"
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


def verified_schedule(history, date):
    return validate_record(history.get(date), date)


def check_schedule(day, state, history, run_date):
    response = fetch_image(day)

    received = datetime.now(KYIV)
    if received.date() != run_date:
        raise RuntimeError("Під час перевірки змінилась доба")

    date = (run_date + timedelta(days=int(day == "tomorrow"))).isoformat()

    if response.status_code == 204:
        current = {"available": False}

        if state.get(day) != current:
            log(f"{day.upper()} | Графік відсутній")
            state[day] = current
        else:
            print(f"{day.upper()} | Без змін")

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

    if raw_previous != current:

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

    state[day] = current

    if previous.get("recognition") == recognition:
        data = verified_schedule(history, date)
        state[day]["recognition"] = recognition

        print(
            f"{day.upper()} | Без змін",
            flush=True
        )

        return "verified", received, data

    process_schedule(
        content,
        day,
        received,
        history
    )

    data = verified_schedule(history, date)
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


def alert_message(days, alerts):
    lines = ["⚙️ Службове сповіщення | Світло Волинь 3.1"]
    for date, kind, duration in alerts:
        formatted = datetime.fromisoformat(date).strftime("%d.%m.%Y")
        state = days[date]
        if kind == "failure":
            title = "Збій триває" if state.get("last_alert_at") else "Збій монітора"
            lines.append(
                f"⚠️ {title} | {formatted} | {duration} хв\n"
                f"{state.get('error', 'Причина невідома')}\n"
                "Непідтверджений графік заблоковано."
            )
        else:
            details = (
                "Графік підтверджено."
                if state["status"] == "verified"
                else "Джерело відповідає, графік відсутній."
            )
            lines.append(f"✅ Роботу відновлено | {formatted}\n{details}")
    return "\n\n".join(lines)


def alert_config():
    token = os.environ.get("MONITOR_ALERT_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("MONITOR_ALERT_CHAT_ID", "").strip()
    digits = chat_id.removeprefix("-")
    if not token or not digits.isascii() or not digits.isdecimal():
        raise RuntimeError("Не задано секрети службових сповіщень")
    if int(chat_id) == 0 or int(chat_id) == -1005797244247:
        raise RuntimeError("Службові сповіщення не можна надсилати в основний канал")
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


def deliver_alerts(days, now, config):
    alerts = collect_alerts(days, now)
    if not alerts:
        return
    send_alert(alert_message(days, alerts), *config)
    for date, kind, _ in alerts:
        if kind == "failure":
            days[date]["last_alert_at"] = timestamp(now)
        else:
            days[date].pop("pending_recovery_at", None)
    print("Службове сповіщення надіслано", flush=True)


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


def main():
    if not API_KEY:
        raise RuntimeError("Не задано MONITOR_API_KEY")

    state = load_json(STATE_FILE)
    history = load_json(SCHEDULES_FILE)
    health = load_json(HEALTH_FILE)
    if health and health.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Невідома версія health.json")
    previous_days = health.get("days", {})
    if not isinstance(previous_days, dict):
        raise ValueError("Некоректний стан монітора")

    started = datetime.now(KYIV)
    days = {}
    errors = 0
    internal_errors = 0

    print("Початок перевірки:", started.isoformat())

    for day, offset in (("today", 0), ("tomorrow", 1)):
        date = (started.date() + timedelta(days=offset)).isoformat()
        previous = previous_days.get(date, {})
        try:
            status, received, data = check_schedule(
                day, state, history, started.date()
            )
            days[date] = record_result(previous, status, received, data)
        except Exception as error:
            message = clean_error(error)
            log(f"{day.upper()} | ПОМИЛКА: {message}")
            days[date] = record_result(
                previous, "error", datetime.now(KYIV), error=message
            )
            errors += 1
            if not isinstance(error, (requests.RequestException, RuntimeError, ValueError)):
                internal_errors += 1
        # Навіть якщо графік зник, раніше отриманий офіційний графік
        # не можна автоматично замінити даними іншого джерела.
        days[date]["previously_available"] = date in history

    save_json(SCHEDULES_FILE, history)
    save_json(STATE_FILE, state)
    snapshot = {
        "schema_version": SCHEMA_VERSION,
        "checked_at": timestamp(datetime.now(KYIV)),
        "days": days
    }
    # Спершу зберегти результат навіть якщо відправлення сповіщення не вдасться.
    write_health = should_write_health(health, snapshot, datetime.now(KYIV))
    if write_health:
        save_json(HEALTH_FILE, snapshot)

    if HEALTH_V2:
        config = alert_config()
        if collect_alerts(days, datetime.now(KYIV)):
            deliver_alerts(days, datetime.now(KYIV), config)
            save_json(HEALTH_FILE, snapshot)
    else:
        print("Перехідний режим: статус запуску зберігає попередню поведінку")

    print("Перевірку завершено")

    # До переходу основного бота зі старої перевірки GitHub Actions
    # не змінюємо значення успішного запуску.
    # Після переходу помилки джерел відображаються в health.json і Telegram;
    # справжні помилки програми/надсилання/збереження й надалі завершують run помилкою.
    if internal_errors or (errors and not HEALTH_V2):
        raise SystemExit(1)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("normal", "test-alert"), default="normal")
    args = parser.parse_args()
    if args.mode == "test-alert":
        send_alert(
            "✅ Тест службових сповіщень | Світло Волинь 3.1",
            *alert_config()
        )
        print("Тестове службове сповіщення надіслано")
    else:
        main()
