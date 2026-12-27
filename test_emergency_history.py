import json
from datetime import datetime, timedelta
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from emergency_classifier import KYIV, Message
from emergency_history import load, process, digest, identity

T = datetime(2026, 12, 26, 9, tzinfo=KYIV)
ACTIVE = "На Волині введено ГАВ"
CANCEL = "На Волині ГАВ скасовано"


def msg(i=1, text=ACTIVE, minutes=0, publisher="volynoblenergo"):
    return Message(publisher, "telegram", str(i), T + timedelta(minutes=minutes),
                   text, official=True, source_id=publisher + "_telegram")


class HistoryTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db.json"

    def step(self, *messages, mins=0, gaps=()):
        return process(self.path, messages, T + timedelta(minutes=mins), gaps=gaps)

    def mode(self):
        return load(self.path)["status"]["mode"]

    def test_bootstrap(self):
        result = self.step(msg(), msg(2, CANCEL, -900))
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.assertFalse(result["potential_notifications"])

    def test_restart(self):
        self.step()
        self.assertEqual(len(self.step(msg())["potential_notifications"]), 1)
        self.assertFalse(self.step(msg(), mins=5)["potential_notifications"])
        self.assertEqual(len(load(self.path)["changes"]), 1)

    def test_transitions(self):
        self.step(msg())
        self.step(msg(2, CANCEL, 5), mins=5)
        self.assertEqual(self.mode()["value"], "INACTIVE")
        self.step(msg(3, ACTIVE, 10), mins=10)
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.assertEqual(len(load(self.path)["changes"]), 3)

    def test_order(self):
        for items in [(msg(), msg(2, CANCEL, 5)), (msg(2, CANCEL, 5), msg())]:
            self.step(*items, mins=10)
            self.assertEqual(self.mode()["value"], "INACTIVE")
            self.path.unlink()
        self.step(msg(2, CANCEL, 5), mins=10)
        self.step(msg(), mins=11)
        self.assertEqual(self.mode()["value"], "INACTIVE")

    def test_time_priority(self):
        self.step(msg())
        self.step(replace(msg(2, CANCEL, 5), event_at=T-timedelta(minutes=1)), mins=6)
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_stale(self):
        self.step(msg())
        self.step(mins=720)
        self.assertTrue(self.mode()["stale"])
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.step(msg(2, CANCEL, 1), mins=1500)
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_unsafe(self):
        for text in ["В Україні діють ГАВ", "У Києві введено ГАВ",
                     "На Волині ГАВ не введено", "У Луцьку введено ГАВ",
                     "У частині Волині введено ГАВ", "На Волині можливі ГАВ"]:
            with self.subTest(text=text):
                self.step(msg(text=text))
                self.assertEqual(self.mode()["value"], "UNKNOWN")
                self.path.unlink()

    def test_missing_time(self):
        self.step(replace(msg(), published_at=None), replace(msg(2), official=False))
        self.assertEqual(self.mode()["value"], "UNKNOWN")
        self.assertTrue(self.mode()["review"])

    def test_future(self):
        self.step(msg(text="На Волині з 11:00 введено ГАВ"))
        self.assertEqual(self.mode()["value"], "UNKNOWN")
        self.assertEqual(load(self.path)["status"]["warning"]["value"], "POTENTIAL")
        self.step(mins=180)
        self.assertEqual(self.mode()["value"], "UNKNOWN")

    def test_independent(self):
        r = self.step(msg(), msg(2, "На Волині через обстріли знеструмлено частину споживачів"),
                      msg(3, "У Луцьку аварія на лінії"), msg(4, "На Волині можливі відключення поза графіком"))
        self.assertEqual([v["value"] for v in r["status"].values()],
                         ["ACTIVE", "REPORTED", "REPORTED", "POTENTIAL"])
        self.step(msg(5, "На Волині частково відновлено електропостачання", 5), mins=5)
        self.assertEqual(load(self.path)["status"]["damage"]["value"], "PARTIAL")
        self.step(msg(6, "На Волині повністю відновлено електропостачання", 10),
                  msg(7, "Оновлено ГПВ на завтра", 10), mins=10)
        self.assertEqual(load(self.path)["status"]["damage"]["value"], "RESTORED")
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.assertEqual(load(self.path)["status"]["local"]["value"], "REPORTED")

    def test_reprints(self):
        original = replace(msg(8557, "На Волині через обстріли знеструмлено будинки", publisher="minenergo"),
                           url="https://t.me/energyofukraine/8557")
        copies = [Message(p, "rss", str(i), T+timedelta(hours=1), original.text,
                          original_url=original.url, source_id=p)
                  for i,p in enumerate(["suspilne","ukrinform","interfax"])]
        self.step(*copies, mins=60)
        self.assertEqual(load(self.path)["status"]["damage"]["value"], "UNKNOWN")
        self.step(original, mins=61)
        db = load(self.path)
        self.assertEqual(len({v[-1]["group"] for v in db["records"].values()}), 1)
        self.assertEqual(len(db["status"]["damage"]["proof"]), 1)
        self.step(*copies, mins=720)
        self.assertTrue(load(self.path)["status"]["damage"]["stale"])

    def test_weak_copy(self):
        self.step(msg(), replace(msg(2, publisher="media"), official=False))
        groups = {v[-1]["group"] for v in load(self.path)["records"].values()}
        self.assertEqual(len(groups), 2)

    def test_platform_copy(self):
        self.step(msg(), replace(msg(2, minutes=5), platform="html", source_id="site"), mins=6)
        self.assertEqual(len({v[-1]["group"] for v in load(self.path)["records"].values()}), 1)
        self.assertEqual(len(self.mode()["proof"]), 1)

    def test_conflict(self):
        self.step(msg())
        self.step(msg(2, CANCEL, 10, "minenergo"), mins=10)
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.assertTrue(self.mode()["conflict"])
        self.step(msg(3, CANCEL, 15), mins=15)
        self.assertEqual(self.mode()["value"], "INACTIVE")
        self.assertFalse(self.mode()["conflict"])

    def test_tie(self):
        self.step(msg(), msg(2, CANCEL, publisher="ukrenergo"))
        self.assertTrue(self.mode()["conflict"])
        self.assertEqual(self.mode()["value"], "UNKNOWN")

    def test_revision(self):
        self.step(msg())
        edit = replace(msg(text="Спростовано повідомлення про ГАВ на Волині"), edited_at=T+timedelta(minutes=2))
        r = self.step(edit, mins=2)
        self.assertEqual(r["log"][0][0], "EDIT")
        self.assertTrue(self.mode()["review"])
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.step(msg(), mins=3)
        self.assertEqual(len(load(self.path)["records"][identity(msg())]), 2)

    def test_gaps(self):
        self.step(msg())
        self.step(gaps=["telegram"], mins=60)
        self.assertTrue(self.mode()["incomplete"])
        self.step(msg(2, CANCEL, 15), mins=1600)
        self.assertTrue(self.mode()["stale"])
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.step(msg(3, CANCEL, 1601), mins=1602)
        self.assertEqual(self.mode()["value"], "INACTIVE")

    def test_prune(self):
        self.step(msg(), msg(2, "Свято"))
        self.step(mins=31*1440)
        db = load(self.path)
        self.assertEqual(list(db["records"]), [identity(msg())])
        self.assertTrue(self.mode()["proof"])

    def test_corruption(self):
        for raw in ["", "null", "{", "{}", '[]', '{"schema_version":2}']:
            self.path.write_text(raw)
            with self.assertRaises(ValueError):
                self.step()
            self.assertEqual(self.path.read_text(), raw)

    def test_structure(self):
        self.step(msg())
        db = load(self.path)
        db["records"].clear()
        self.path.write_text(json.dumps(dict(db, checksum=digest(db))))
        with self.assertRaises(ValueError):
            self.step()

    def test_interrupted(self):
        self.step(msg())
        old = self.path.read_bytes()
        for target in ["os.replace", "os.fsync", "json.dump"]:
            with patch("emergency_history."+target, side_effect=OSError), self.assertRaises(OSError):
                self.step(msg(2, CANCEL, 2), mins=2)
            self.assertEqual(self.path.read_bytes(), old)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_revision_cannot_reverse(self):
        self.step(msg())
        edit = replace(msg(text=CANCEL), event_at=T+timedelta(minutes=3),
                       edited_at=T+timedelta(minutes=4))
        self.step(edit, mins=5)
        self.assertTrue(self.mode()["review"])
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.step(msg(2, CANCEL, 10), mins=10)
        self.assertEqual(self.mode()["value"], "INACTIVE")
        self.assertFalse(self.mode()["review"])

    def test_retraction_separate(self):
        self.step(msg())
        self.step(msg(2, "Спростовано фейк про ГАВ на Волині", 5), mins=5)
        self.assertTrue(self.mode()["review"])
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_reintroduced_same_words(self):
        self.step(msg(), msg(2, CANCEL, 1), msg(3, ACTIVE, 2), mins=3)
        db = load(self.path)
        self.assertEqual(len({rows[-1]["group"] for rows in db["records"].values()}), 3)
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_late_before_conflict(self):
        self.step(msg(), msg(2, CANCEL, 10), msg(3, ACTIVE, 10, "minenergo"), mins=10)
        self.step(msg(4, CANCEL, 5), mins=12)
        self.assertTrue(self.mode()["conflict"])
        self.assertEqual(self.mode()["value"], "ACTIVE")

    def test_publication_from_future(self):
        self.step(msg(minutes=15))
        self.step(mins=20)
        self.assertEqual(self.mode()["value"], "UNKNOWN")

    def test_same_batch_edit(self):
        edit = replace(msg(text=CANCEL), edited_at=T+timedelta(minutes=1))
        self.step(edit, msg(), mins=2)
        self.assertEqual(len(load(self.path)["records"][identity(msg())]), 2)
        self.assertTrue(self.mode()["review"])
        self.assertEqual(self.mode()["value"], "UNKNOWN")

    def test_copy_not_new_event(self):
        self.step(msg())
        result = self.step(replace(msg(3), platform="html", source_id="site"))
        self.assertFalse(result["new_events"])
        self.assertFalse(result["potential_notifications"])

    def test_tamper(self):
        self.step(msg())
        raw = self.path.read_text(encoding="utf-8").replace('"ACTIVE"', '"INACTIVE"')
        self.path.write_text(raw, encoding="utf-8")
        with self.assertRaises(ValueError):
            self.step()
        self.assertEqual(self.path.read_text(encoding="utf-8"), raw)

    def test_retained_revision(self):
        self.step(msg())
        self.step(msg(text="Виправлення"), mins=5)
        self.step(mins=32*1440)
        self.assertEqual(self.mode()["value"], "ACTIVE")
        self.assertTrue(self.mode()["review"])
        self.assertEqual(len(load(self.path)["records"][identity(msg())]), 2)

    def test_authority(self):
        self.step(msg(publisher="ukrenergo"))
        self.step(msg(2, CANCEL, 1, "volynoblenergo"), mins=2)
        self.assertEqual(self.mode()["value"], "INACTIVE")

    def test_no_unconfirmed_reversal(self):
        self.step(msg())
        for i, text in enumerate(["У Волинській області ГАВ не скасовано",
                                  "У Луцьку скасовано ГАВ", "ГАВ скасовано в окремих громадах Волині",
                                  "На Волині ГАВ будуть скасовані", "На Волині діють ГПВ"], 2):
            self.step(msg(i, text, i), mins=i)
            self.assertEqual(self.mode()["value"], "ACTIVE")
