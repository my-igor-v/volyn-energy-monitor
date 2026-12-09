
import os
import json
import hashlib
import requests
import time

from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

URL = "https://volyn-energy-monitor.mykh-ihor.workers.dev"

API_KEY = os.environ["MONITOR_API_KEY"]
KYIV = ZoneInfo("Europe/Kyiv")

ARCHIVE = Path("archive")
IMAGES = ARCHIVE / "images"
STATE_FILE = ARCHIVE / "state.json"
LOG_FILE = ARCHIVE / "monitor.log"

IMAGES.mkdir(parents=True, exist_ok=True)

HEADERS = {
    "X-API-Key": API_KEY
}


def log(message):
    now = datetime.now(KYIV)
    line = f"[{now:%Y-%m-%d %H:%M:%S}] {message}"

    print(line, flush=True)

    with LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(line + "\n")


def load_state():
    if STATE_FILE.exists():
        return json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

    return {}


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    temporary.replace(STATE_FILE)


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


def check_schedule(day, state):
    response = fetch_image(day)
    if response.status_code == 204:
        current = {"available": False}

        if state.get(day) != current:
            log(f"{day.upper()} | Графік відсутній")
            state[day] = current
        else:
            print(f"{day.upper()} | Без змін")

        return

    if response.status_code != 200:
        raise RuntimeError(
            f"HTTP {response.status_code}: "
            f"{response.text[:300]}"
        )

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

    if previous == current:
        print(f"{day.upper()} | Без змін")
        return

    now = datetime.now(KYIV)

    if previous.get("sha256") != checksum:
        filename = IMAGES / (
            f"{now:%Y-%m-%d_%H-%M-%S}_{day}.png"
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

    state[day] = current


def main():
    state = load_state()
    errors = 0

    print(
        "Початок перевірки:",
        datetime.now(KYIV).isoformat()
    )

    for day in ("today", "tomorrow"):
        try:
            check_schedule(day, state)

        except Exception as error:
            log(f"{day.upper()} | ПОМИЛКА: {error}")
            errors += 1

    save_state(state)

    print("Перевірку завершено")

    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
