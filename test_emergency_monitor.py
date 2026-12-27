from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import requests
import emergency_monitor as mon
import emergency_store as store
from emergency_classifier import Message
from test_emergency_history import T, msg, CANCEL
from test_emergency_sources import POST, response

ALL = mon.adapters.sources()
A, B, C, HTML, RSS, UKR, INTER, KMU = ALL


def item(s, i=1, minutes=0):
    return Message(s.publisher, s.platform, str(i), T+timedelta(minutes=minutes),
                   "Новини", source_id=s.id, official=s.official)


def success(*messages):
    return mon.Result(messages, 200)


def failing(source):
    time.sleep(10)
    return success(item(source))


def fixture_worker(source):
    return success(item(source))


def body(data):
    r = response(200)
    r._content = data.encode()
    return r


class MonitorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.responses = {}

    def run_fake(self, pending, deadline):
        return {s.id: self.responses.get(s.id, success(item(s))) for s in pending}

    def step(self, minute, entries=ALL, init=False, **kwargs):
        return mon.cycle(self.folder, enabled=True, initialize=init, now=T+timedelta(minutes=minute),
                         run=self.run_fake, entries=entries, **kwargs)

    def state(self):
        return store.read(self.folder)[0]

    def health(self, source=A):
        return self.state()["health"][source.id]

    def test_disabled(self):
        runner = Mock()
        self.assertTrue(mon.cycle(self.folder, run=runner)["disabled"])
        runner.assert_not_called()
        self.assertFalse(list(self.folder.iterdir()))

    def test_schedule(self):
        self.assertEqual(len(self.step(0, init=True)["checked"]), 8)
        self.assertEqual(self.step(4)["checked"], [])
        self.assertEqual(self.step(5)["checked"], [A.id,B.id,C.id])
        self.assertEqual(len(self.step(15)["checked"]), 7)
        self.assertEqual(len(self.step(30)["checked"]), 8)
        self.assertEqual(self.health()["condition"], "UNCHANGED")
        self.assertEqual(self.health()["failures"], 0)

    def test_disabled_source(self):
        self.assertEqual(self.step(0,[replace(A,enabled=False),B],True)["checked"],[B.id])

    def test_partial(self):
        self.responses[B.id] = mon.Result((item(B),),200,partial=True)
        result = self.step(0,init=True)
        self.assertIn(B.id,result["gaps"])
        self.assertEqual(self.health(B)["condition"],"PARTIAL")

    def test_missing_head(self):
        self.step(0,init=True)
        (self.folder/"HEAD.json").unlink()
        self.assertEqual(self.step(5,init=True)["error"],"HISTORY_LOST")

    def test_full_loss_after_init(self):
        self.step(0,init=True)
        for name in ("HEAD.json","state.json","backup.json"):
            (self.folder/name).unlink()
        self.assertEqual(self.step(5)["error"],"HISTORY_LOST")

    def test_both_damaged(self):
        self.step(0,init=True)
        for name in ("state.json","backup.json"):
            (self.folder/name).write_bytes(b"")
        self.assertEqual(self.step(5)["error"],"HISTORY_LOST")

    def test_shared_source_not_independent(self):
        original = replace(msg(8557,publisher=A.publisher),url="https://t.me/energyofukraine/8557")
        self.responses[A.id] = success(original)
        for s in [RSS, UKR, INTER]:
            self.responses[s.id] = success(replace(item(s), original_url=original.url,
                original_publisher=A.publisher,original_id="8557",text=original.text))
        self.step(0,init=True)
        db = self.state()["history"]
        self.assertEqual(len(db["status"]["mode"]["proof"]),1)
        self.assertEqual(len({v[-1]["group"] for v in db["records"].values()}),1)

    def test_delayed_task(self):
        self.responses[A.id] = mon.Result((item(A),),200,attempted=mon.stamp(T+timedelta(seconds=8)))
        self.step(1,init=True)
        self.assertNotIn(A.id,self.step(5)["checked"])
        self.assertIn(A.id,self.step(6)["checked"])

    def test_workflow_is_not_live(self):
        root = Path(__file__).parent
        template = (root/"templates"/"emergency-monitor.yml").read_text(encoding="utf8")
        self.assertIn("vars.EMERGENCY_MONITOR_ENABLED == 'true'",template)
        self.assertIn("HEAD:refs/heads/emergency-state",template)
        self.assertNotIn("--force",template)
        self.assertNotIn("cloud_monitor.py",template)
        self.assertFalse((root/".github"/"workflows"/"emergency-monitor.yml").exists())

    def test_one_failure(self):
        self.responses[A.id] = mon.Result(error="NETWORK")
        r = self.step(0, init=True)
        self.assertEqual(r["gaps"], [A.id])
        self.assertEqual(self.health(B)["condition"], "OK")
        self.assertEqual(self.health()["failures"], 1)
        self.assertEqual([e["kind"] for e in r["diagnostics"]], ["UNAVAILABLE"])
        self.assertFalse(self.step(5)["diagnostics"])
        self.assertEqual(self.step(30)["diagnostics"][0]["kind"], "PROLONGED")
        self.assertEqual(self.health()["downtime_seconds"],1800)
        self.responses.clear()
        self.assertEqual(self.step(35)["diagnostics"][0]["kind"], "RECOVERED")
        self.assertEqual(self.health()["failures"],0)
        self.assertTrue(self.health()["recovered_at"])
        self.assertFalse(self.step(40)["diagnostics"])

    def test_platforms(self):
        for failed in ({"telegram"}, {"html"}, {"rss"}, {"rss","telegram"}, {"rss","html","telegram"}):
            with self.subTest(failed=failed):
                self.responses = {s.id: mon.Result(error="HTTP",http=403) for s in ALL if s.platform in failed}
                r = self.step(getattr(self,"minute",0), init=True)
                self.minute = getattr(self,"minute",0)+30
                self.assertEqual(set(r["gaps"]),set(self.responses))
                self.assertEqual(len(r["checked"]),8)

    def test_retry_after(self):
        get = Mock(return_value=response(429,"1200"))
        self.responses[A.id] = mon.poll(A,get)
        self.step(0,init=True)
        self.assertEqual(self.health()["http"],429)
        self.assertNotIn(A.id,self.step(15)["checked"])
        self.assertIn(A.id,self.step(20)["checked"])
        get.assert_called_once()

    def test_poll(self):
        for data, expected in [("", "EMPTY"), ("<html>login</html>", "STRUCTURE"), (POST,"")]:
            self.assertEqual(mon.poll(A,Mock(return_value=body(data))).error,expected)
        self.assertEqual(mon.poll(RSS,Mock(return_value=body("<rss>"))).error,"STRUCTURE")
        with patch("emergency_sources.time.sleep"):
            get = Mock(side_effect=requests.Timeout())
            self.assertEqual(mon.poll(A,get).error,"NETWORK")
            self.assertEqual(get.call_count,2)

    def test_quiet(self):
        self.step(0,init=True)
        r = self.step(49*60)
        self.assertEqual(self.health()["condition"], "STALE")
        self.assertEqual(self.health(HTML)["condition"], "UNCHANGED")
        self.assertTrue(any(e["kind"]=="QUIET" for e in r["diagnostics"]))
        self.assertFalse(self.step(49*60+5)["diagnostics"])
        self.assertTrue(self.step(74*60)["diagnostics"])

    def test_overlap(self):
        self.responses[A.id] = success(item(A,1), item(A,10))
        self.step(0,init=True)
        self.responses[A.id] = success(item(A,10),item(A,99,4))
        self.assertFalse(self.step(5)["gaps"])
        self.responses[A.id] = success(item(A,110,8))
        self.assertEqual(self.step(10)["gaps"], [A.id])
        self.assertEqual(self.state()["history"]["gaps"], [A.id])
        self.assertTrue(self.health()["gap_at"])
        self.assertFalse(self.step(15)["gaps"])

    def test_rss_eviction(self):
        self.step(0,init=True)
        self.responses[RSS.id] = success(item(RSS,25,14))
        self.assertIn(RSS.id,self.step(15)["gaps"])
        self.assertTrue(self.health(RSS)["gap"])

    def test_regression(self):
        self.step(0,init=True)
        self.responses[A.id] = success(item(A,0,-2))
        self.step(5)
        self.assertEqual(self.health()["condition"],"REGRESSED")
        self.assertEqual(self.health()["window"],["1"])

    def test_recovery_after_outage(self):
        self.responses[A.id] = success(msg(publisher=A.publisher))
        self.step(0,init=True)
        self.responses = {s.id: mon.Result(error="NETWORK") for s in ALL}
        r = self.step(800)
        self.assertEqual(r["status"]["mode"]["value"],"ACTIVE")
        self.assertTrue(any(e["kind"]=="STALE" for e in r["diagnostics"]))
        self.responses = {A.id:success(msg(10,CANCEL,805,A.publisher))}
        r = self.step(810)
        self.assertIn(A.id,r["gaps"])
        self.assertEqual(r["status"]["mode"]["value"],"INACTIVE")
        self.assertTrue(self.health()["recovered_at"])

    def test_status_conflict(self):
        self.responses = {A.id:success(msg(publisher=A.publisher)),
                          B.id:success(msg(2,CANCEL,publisher=B.publisher))}
        r = self.step(0,init=True)
        self.assertIn("CONFLICT",[e["kind"] for e in r["diagnostics"]])
        self.assertFalse(self.step(5)["diagnostics"])

    def test_no_implicit_init(self):
        self.assertEqual(self.step(0)["error"],"HISTORY_LOST")
        self.assertFalse(self.step(5)["diagnostics"])

    def test_repair(self):
        self.step(0,init=True)
        path = self.folder/"state.json"
        path.write_bytes(b"{")
        r = self.step(5)
        self.assertIn("HISTORY_RESTORED",[e["kind"] for e in r["diagnostics"]])
        self.assertEqual(path.read_bytes(),(self.folder/"backup.json").read_bytes())
        path.unlink()
        self.step(10)
        self.assertTrue(path.exists())

    def test_old_backup(self):
        self.step(0,init=True)
        path = self.folder/"backup.json"
        old = path.read_bytes()
        self.step(5)
        path.write_bytes(old)
        (self.folder/"state.json").unlink()
        self.assertEqual(self.step(10,init=True)["error"],"HISTORY_LOST")
        self.assertEqual(path.read_bytes(),old)

    def test_lock(self):
        with store.writer(self.folder):
            with self.assertRaises(store.Conflict):
                self.step(0,init=True)

    def test_stale_write(self):
        self.step(0,init=True)
        old, token, _ = store.read(self.folder)
        self.step(5)
        with self.assertRaises(store.Conflict):
            store.save(self.folder,old,token)
        with self.assertRaises(store.Conflict):
            self.step(1)

    def test_save_failure(self):
        self.step(0,init=True)
        original = store.atomic
        def interrupted(path, data):
            if path.name=="HEAD.json":
                raise OSError()
            original(path,data)
        with patch.object(store,"atomic",interrupted):
            self.assertEqual(self.step(5)["error"],"SAVE_FAILED")
        self.assertEqual(self.health()["last_attempt"],mon.stamp(T))
        self.assertTrue(self.step(10)["checked"])

    def test_timeout_pool(self):
        start = time.monotonic()
        r = mon.parallel([A],start+0.4,failing)
        self.assertEqual(r[A.id].error,"BUDGET")
        self.assertLess(time.monotonic()-start,5)

    def test_real_pool_offline(self):
        rows = mon.parallel(ALL,time.monotonic()+15,fixture_worker)
        self.assertEqual(sum(bool(r.messages) for r in rows.values()),8)

    def test_budget(self):
        self.step(0,init=True)
        self.assertEqual(self.step(5,budget=0)["error"],"BUDGET")
        self.assertEqual(self.health()["last_attempt"],mon.stamp(T))
