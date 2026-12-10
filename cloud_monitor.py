
import os
import json
import hashlib
import requests
import time

from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from io import BytesIO

from recognize_schedule import validate_schedule


URL = "https://volyn-energy-monitor.mykh-ihor.workers.dev"

API_KEY = os.environ["MONITOR_API_KEY"]
KYIV = ZoneInfo("Europe/Kyiv")

ARCHIVE = Path("archive")
IMAGES = ARCHIVE / "images"

STATE_FILE = ARCHIVE / "state.json"
LOG_FILE = ARCHIVE / "monitor.log"

SCHEDULES_FILE = ARCHIVE / "schedules.json"
SCHEDULES_LOG = ARCHIVE / "schedules.log"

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
                f"Спроба {attempt}/3 | {error}",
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

        return

    if status == "unchanged":
        print(
            f"{day.upper()} | 3.1 | "
            f"{result['reason']}",
            flush=True
        )

        return

    data = result["data"]

    history[data["date"]] = data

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


def check_schedule(day, state, history):
    response = fetch_image(day)

    received = datetime.now(KYIV)

    if response.status_code == 204:
        current = {"available": False}

        if state.get(day) != current:
            log(f"{day.upper()} | Графік відсутній")
            state[day] = current
        else:
            print(f"{day.upper()} | Без змін")

        return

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
        "checked_date": received.date().isoformat()
    }

    state[day] = current

    if previous.get("recognition") == recognition:
        state[day]["recognition"] = recognition

        print(
            f"{day.upper()} | Без змін",
            flush=True
        )

        return

    process_schedule(
        content,
        day,
        received,
        history
    )

    state[day]["recognition"] = recognition


def main():
    state = load_json(STATE_FILE)
    history = load_json(SCHEDULES_FILE)

    errors = 0

    print(
        "Початок перевірки:",
        datetime.now(KYIV).isoformat()
    )

    for day in ("today", "tomorrow"):
        try:
            check_schedule(
                day,
                state,
                history
            )

        except Exception as error:
            log(f"{day.upper()} | ПОМИЛКА: {error}")
            errors += 1

    save_json(SCHEDULES_FILE, history)
    save_json(STATE_FILE, state)

    print("Перевірку завершено")

    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
