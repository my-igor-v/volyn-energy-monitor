
import re
import os
import pytesseract

from PIL import Image, ImageOps
from pathlib import Path
from statistics import median
from datetime import datetime, timedelta


# Шлях до Tesseract для Windows
# На GitHub Actions використовується системний шлях
if os.name == "nt":
    pytesseract.pytesseract.tesseract_cmd = (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    )


COLOR_ON = (180, 196, 209)
COLOR_OFF = (64, 104, 143)

BASE_WIDTH = 1088
BASE_HEIGHT = 1399

FIRST_X = 129
STEP_X = 40.4

ROW_MORNING = 438
ROW_EVENING = 992


def color_distance(a, b):
    return sum(
        (x - y) ** 2
        for x, y in zip(a, b)
    ) ** 0.5


def get_color(image, x, y):
    pixels = []

    for dx in range(-4, 5):
        for dy in range(-4, 5):
            pixels.append(
                image.getpixel((x + dx, y + dy))
            )

    return tuple(
        int(median(pixel[channel] for pixel in pixels))
        for channel in range(3)
    )


def recognize_schedule(path):
    with Image.open(path) as source:
        image = source.convert("RGB")

    scale_x = image.width / BASE_WIDTH
    scale_y = image.height / BASE_HEIGHT

    slots = []

    for row in (ROW_MORNING, ROW_EVENING):
        for column in range(24):
            x = round(
                (FIRST_X + column * STEP_X) * scale_x
            )

            y = round(row * scale_y)

            color = get_color(image, x, y)

            distance_on = color_distance(
                color, COLOR_ON
            )

            distance_off = color_distance(
                color, COLOR_OFF
            )

            if (
                min(distance_on, distance_off) > 45
                or abs(distance_on - distance_off) < 30
            ):
                raise ValueError(
                    f"Невідомий колір: {color}, "
                    f"комірка {len(slots) + 1}"
                )

            slots.append(
                int(distance_off < distance_on)
            )

    return slots


def recognize_header(path):
    with Image.open(path) as image:
        width, height = image.size

        header = image.crop(
            (0, 0, width, int(height * 0.16))
        )

        header = ImageOps.grayscale(header)
        header = ImageOps.autocontrast(header)

        header = header.resize(
            (header.width * 2, header.height * 2),
            Image.Resampling.LANCZOS
        )

        text = pytesseract.image_to_string(
            header,
            lang="eng",
            config=(
                "--psm 6 "
                "-c tessedit_char_whitelist=0123456789.:"
            ),
            timeout=20
        )

    lines = text.splitlines()

    pattern = (
        r"^(\d{2}:\d{2})\s*"
        r"(\d{2}\.\d{2}\.\d{4})$"
    )

    matches = []

    for index, line in enumerate(lines):
        match = re.fullmatch(
            pattern, line.strip()
        )

        if match:
            matches.append((index, match))

    if len(matches) != 1:
        raise ValueError(
            "Не вдалося однозначно визначити "
            "час оновлення"
        )

    index, match = matches[0]

    updated = datetime.strptime(
        f"{match.group(2)} {match.group(1)}",
        "%d.%m.%Y %H:%M"
    )

    if index == 0:
        raise ValueError(
            "Не знайдено рядок дати графіка"
        )

    schedule_match = re.match(
        r"^(\d{2}\.\d{2}\.\d{4})(?!\d)",
        lines[index - 1].strip()
    )

    if not schedule_match:
        raise ValueError(
            "Не вдалося визначити дату графіка"
        )

    schedule_date = datetime.strptime(
        schedule_match.group(1),
        "%d.%m.%Y"
    ).date()

    return schedule_date, updated


def format_time(slot):
    minutes = slot * 30

    return (
        f"{minutes // 60:02d}:"
        f"{minutes % 60:02d}"
    )


def get_intervals(slots):
    intervals = []
    start = None

    for i, value in enumerate(slots + [0]):
        if value == 1 and start is None:
            start = i

        elif value == 0 and start is not None:
            intervals.append(
                f"{format_time(start)}–"
                f"{format_time(i)}"
            )

            start = None

    return intervals


def validate_schedule(path, received, day, history):
    if day not in ("today", "tomorrow"):
        raise ValueError("Невідомий тип графіка")

    schedule_date, updated = recognize_header(path)

    expected_date = received.date()

    if day == "tomorrow":
        expected_date += timedelta(days=1)

    if schedule_date != expected_date:
        return {
            "status": "rejected",
            "reason": (
                f"Неправильна дата: {schedule_date}, "
                f"очікується {expected_date}"
            )
        }

    if updated > received.replace(tzinfo=None):
        return {
            "status": "rejected",
            "reason": "Час оновлення в майбутньому"
        }

    slots = recognize_schedule(path)

    if len(slots) != 48:
        raise ValueError(
            "Некоректна кількість комірок"
        )

    key = schedule_date.isoformat()
    previous = history.get(key)

    if previous:
        previous_updated = datetime.fromisoformat(
            previous["updated"]
        )

        if updated < previous_updated:
            return {
                "status": "rejected",
                "reason": "Старіша версія графіка"
            }

        if updated == previous_updated:
            if slots == previous["slots"]:
                return {
                    "status": "unchanged",
                    "reason": "Повторний графік"
                }

            return {
                "status": "rejected",
                "reason": (
                    "Різні графіки з однаковим "
                    "часом оновлення"
                )
            }

    changed = (
        previous is None
        or previous["slots"] != slots
    )

    data = {
        "date": key,
        "updated": updated.isoformat(),
        "received": received.isoformat(),
        "queue": "3.1",
        "slots": slots,
        "intervals": get_intervals(slots),
        "off_minutes": sum(slots) * 30
    }

    return {
        "status": "accepted",
        "changed": changed,
        "data": data
    }
