"""Offline schedule header regression cases."""
import unittest
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch

from PIL import Image, UnidentifiedImageError
import recognize_schedule as schedule


class HeaderTests(unittest.TestCase):
    def setUp(self):
        buf = BytesIO()
        Image.new("L", (1088, 1399), 255).save(buf, "PNG")
        self.png = buf.getvalue()

    def read(self, *outputs):
        with patch.object(schedule.pytesseract, "image_to_string", side_effect=outputs) as ocr:
            pair = schedule.recognize_header(BytesIO(self.png))
            self.assertEqual(ocr.call_count, len(outputs))
            return pair

    def test_table_and_joined_update(self):
        self.assertEqual(self.read("602.01.2027 66.565\n21:5801.01.2027", "02.01.2027"),
                         (date(2027, 1, 2), datetime(2027, 1, 1, 21, 58)))

    def test_previous_layouts(self):
        for row in ("24.12.2026", "24.12.2026 12 24"):
            self.assertEqual(self.read(row + "\n09:30 24.12.2026")[0], date(2026, 12, 24))

    def test_year_boundary_and_validation(self):
        for value, stamp, status in (("01.01.2027", "21:58", "accepted"),
                                     ("01.01.2026", "21:58", "rejected"),
                                     ("01.01.2027", "22:01", "rejected")):
            source = schedule.ScheduleImage(self.png)
            with patch.object(schedule.pytesseract, "image_to_string",
                              side_effect=[f"invalid\n{stamp}31.12.2026", value]), \
                    patch.object(source, "slots", return_value=[0]*48):
                result = schedule.validate_schedule(source, datetime(2026, 12, 31, 22), "tomorrow", {})
                self.assertEqual(result["status"], status)

    def test_invalid_conflicting_and_ambiguous_dates(self):
        for outputs in [("31.02.2027",), ("02.01.2027 03.01.2027",),
                        ("602.01.2027", "03.01.2027"), ("?", "02.01.2027 11"),
                        ("?", "31.02.2027"), ("?", "")]:
            with self.subTest(outputs=outputs), self.assertRaises(ValueError):
                self.read(outputs[0] + "\n21:5801.01.2027", *outputs[1:])

    def test_update_must_be_unique_and_valid(self):
        for suffix in ("", "25:5801.01.2027", "21:5801.01.2027\n21:5901.01.2027"):
            with self.assertRaises(ValueError):
                self.read("02.01.2027\n" + suffix)

    def test_corrupt_image(self):
        with self.assertRaises(UnidentifiedImageError):
            schedule.recognize_header(BytesIO(b"broken"))
