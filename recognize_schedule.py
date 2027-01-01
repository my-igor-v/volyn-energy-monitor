
import re
import os
import pytesseract

from PIL import Image, ImageOps
from pathlib import Path
from io import BytesIO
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

# Центри рядків усіх підчерг для вихідного шаблону 1088 × 1399.
# Для чинної 3.1 залишаємо її перевірені координати без змін.
DEFAULT_QUEUE = "3.1"
ROW_FIRST_MORNING = 279
ROW_FIRST_EVENING = 833
ROW_STEP = 37.3
SUPPORTED_QUEUES = tuple(
    f"{group}.{subgroup}"
    for group in range(1, 7)
    for subgroup in (1, 2)
)


def queue_rows(queue):
    if queue not in SUPPORTED_QUEUES:
        raise ValueError(f"Невідома група: {queue}")
    if queue == DEFAULT_QUEUE:
        return ROW_MORNING, ROW_EVENING
    group, subgroup = map(int, queue.split("."))
    index = (group - 1) * 2 + subgroup - 1
    return (
        ROW_FIRST_MORNING + index * ROW_STEP,
        ROW_FIRST_EVENING + index * ROW_STEP,
    )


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


def recognize_schedule(path, queue=DEFAULT_QUEUE):
    with Image.open(path) as source:
        image = source.convert("RGB")
    return recognize_queue(image, queue)


def recognize_schedules(path, queues=SUPPORTED_QUEUES):
    """Зчитати кілька груп з одного відкриття зображення."""
    with Image.open(path) as source:
        image = source.convert("RGB")
    return {queue: recognize_queue(image, queue) for queue in queues}


def recognize_queue(image, queue):
    rows = queue_rows(queue)
    scale_x = image.width / BASE_WIDTH
    scale_y = image.height / BASE_HEIGHT

    slots = []

    for row in rows:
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

    # The totals table shares the date row. Keep the full header for legacy
    # layouts, but retry only the printed date when OCR joins adjacent digits.
    row = lines[index - 1].strip() if index else ""
    date_pattern = r"\d{2}\.\d{2}\.\d{4}"
    candidates = re.findall(date_pattern, row)
    if len(candidates) > 1:
        raise ValueError("Неоднозначна дата графіка")

    match = re.match(rf"({date_pattern})(?!\d)", row)
    if match:
        value = match.group(1)
    else:
        # Reference PNG 1750 x 2250. Header is already enlarged 2x.
        sx, sy = header.width / 1750, header.height / 360
        region = header.crop((round(155*sx), round(155*sy),
                              round(405*sx), round(207*sy)))
        value = pytesseract.image_to_string(
            region, lang="eng",
            config="--psm 7 -c tessedit_char_whitelist=0123456789.",
            timeout=20
        ).strip()
        if not re.fullmatch(date_pattern, value) or (candidates and candidates != [value]):
            raise ValueError("Не вдалося однозначно визначити дату графіка")

    schedule_date = datetime.strptime(value, "%d.%m.%Y").date()
    return schedule_date, updated


class ScheduleImage:
    """Спільний PNG: розпізнаємо заголовок і декодуємо таблицю один раз."""

    def __init__(self, content):
        self.content = content
        self._header = None
        self._header_error = None
        self._image = None
        self._image_error = None

    def header(self):
        if self._header_error is not None:
            raise self._header_error
        if self._header is None:
            try:
                self._header = recognize_header(BytesIO(self.content))
            except Exception as error:
                self._header_error = error
                raise
        return self._header

    def slots(self, queue):
        if self._image_error is not None:
            raise self._image_error
        if self._image is None:
            try:
                with Image.open(BytesIO(self.content)) as source:
                    self._image = source.convert("RGB")
            except Exception as error:
                self._image_error = error
                raise
        return recognize_queue(self._image, queue)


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


def validate_schedule(path, received, day, history, queue=DEFAULT_QUEUE):
    queue_rows(queue)
    if day not in ("today", "tomorrow"):
        raise ValueError("Невідомий тип графіка")

    schedule_date, updated = (
        path.header() if isinstance(path, ScheduleImage) else recognize_header(path)
    )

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

    slots = (
        path.slots(queue) if isinstance(path, ScheduleImage)
        else recognize_schedule(path, queue)
    )

    if len(slots) != 48:
        raise ValueError(
            "Некоректна кількість комірок"
        )

    key = schedule_date.isoformat()
    previous = history.get(key)

    if previous:
        if previous.get("queue") != queue:
            raise ValueError("Історія графіків належить іншій групі")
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
        "queue": queue,
        "slots": slots,
        "intervals": get_intervals(slots),
        "off_minutes": sum(slots) * 30
    }

    return {
        "status": "accepted",
        "changed": changed,
        "data": data
    }


def main():
    """Локальна діагностика збереженого графіка без API та публікацій."""
    import argparse

    parser = argparse.ArgumentParser(description="Перевірка розпізнавання графіків")
    parser.add_argument("image", type=Path)
    parser.add_argument("--groups", nargs="+", choices=SUPPORTED_QUEUES,
                        default=["3.1", "5.1"])
    args = parser.parse_args()

    schedule_date, updated = recognize_header(args.image)
    print(f"Дата графіка: {schedule_date:%d.%m.%Y}")
    print(f"Оновлено: {updated:%d.%m.%Y %H:%M}")
    for queue, slots in recognize_schedules(args.image, args.groups).items():
        intervals = ", ".join(get_intervals(slots)) or "Без відключень"
        print(f"Група {queue}: {intervals} | Без світла: {sum(slots) * 30} хв")


if __name__ == "__main__":
    main()
