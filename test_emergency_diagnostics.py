"""Offline diagnostics checks. All I/O uses temporary directories and HTTP doubles."""
import base64
from dataclasses import replace
from datetime import timedelta
import gzip
import json
import os
import io
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests
import emergency_monitor as mon
import emergency_diagnostics as report
import emergency_store as store
import emergency_transfer as transfer
from test_emergency_history import T, msg
from test_emergency_monitor import A, B, RSS, HTML, KMU, ALL, item, success, body, POST, response
from test_emergency_pilot import PAGE, URL
from test_emergency_sources import ITEM, feed


class Diagnostics(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.reader = Mock(return_value=(PAGE,1,0,200,len(PAGE.encode())))
        self.post = replace(item(RSS),url=URL,text="Знеструмлено низку областей")

    def step(self, pairs, minute=0):
        def run(pending, deadline):
            return {s.id:pairs[s] for s in pending}
        with patch.object(requests.sessions.Session,"send",side_effect=AssertionError) as send:
            out = mon.cycle(self.folder, enabled=True, initialize=minute==0, entries=list(pairs),
                            now=T+timedelta(minutes=minute),run=run,reader=self.reader)
            send.assert_not_called()
        self.assertNotIn("error",out)
        self.assertNotIn("report_error",out["metrics"])
        return out

    def poll(self, *responses, source=A):
        get = Mock(side_effect=responses)
        with patch.object(mon.adapters,"fetch",side_effect=self.fetch):
            r = mon.poll(source,get=get)
        self.assertEqual(get.call_count,len(responses))
        return r

    fetch_impl = staticmethod(mon.adapters.fetch)

    def fetch(self,*a,**kw):
        return self.fetch_impl(*a,sleep=lambda _:None,**kw)

    def test_success(self):
        out = self.step({A:self.poll(body(POST))})
        row = out["metrics"]["sources"][A.id]
        self.assertEqual((row["http"],row["requests"],row["body_bytes"]),(200,1,len(POST.encode())))
        self.assertEqual((row["found"],row["accepted"],row["rejected"],row["relevant"]),(1,1,0,1))
        self.assertTrue(row["start"] and row["finish"] and row["duration_ms"]>=0)
        self.assertTrue(row["available"] and row["complete"])
        self.assertTrue(row["newest"] and row["last_success"] and row["next_allowed"])
        row = self.step({A:success(item(A))},1)["metrics"]["sources"][A.id]
        self.assertEqual(row["phase"],"NOT_DUE")
        self.assertIsNone(row["http"])
        self.assertIsNone(row["accepted"])
        self.assertEqual(row["requests"],0)

    def test_http_errors(self):
        for k,code in enumerate((403,429,500)):
            responses = [response(code,"60")] if code!=500 else [response(500),response(500)]
            row = self.step({A:self.poll(*responses)},5*k)["metrics"]["sources"][A.id]
            self.assertEqual((row["http"],row["error"]),(code,"HTTP"))
            self.assertEqual(row["retries"],int(code==500))
            self.assertIsNone(row["found"])
            if code!=500:
                self.assertEqual(row["retry_after_s"],60)

    def test_transport_and_retry(self):
        bad = requests.ConnectionError("https://private.local/?token=PRIVATE123")
        out = self.step({A:self.poll(bad,bad),B:self.poll(response(500),body(POST),source=A)})
        self.assertNotIn("PRIVATE123",json.dumps(out))
        row = out["metrics"]["sources"][A.id]
        self.assertIsNone(row["http"])
        self.assertEqual(row["error"],"NETWORK")
        self.assertEqual([a["http"] for a in out["metrics"]["sources"][B.id]["attempts"]],[500,200])

    def test_all_down(self):
        out = self.step({s:mon.Result(error="NETWORK") for s in ALL})
        self.assertTrue(out["metrics"]["all_down"])
        self.assertEqual(out["metrics"]["available"],0)
        self.assertEqual(len(out["metrics"]["sources"]),8)
        self.assertEqual(out["status"]["mode"]["value"],"UNKNOWN")

    def test_empty_and_malformed(self):
        rows = self.step({A:self.poll(body(" ")),RSS:self.poll(body("<invalid"),source=RSS)})["metrics"]["sources"]
        self.assertEqual(rows[A.id]["error"],"EMPTY")
        self.assertEqual(rows[RSS.id]["error"],"STRUCTURE")
        self.assertIsNone(rows[RSS.id]["found"])

    def test_partial_and_coalesced(self):
        data = feed(ITEM*2+"<item></item>"+ITEM.replace("https://","http://"))
        r = self.poll(body(data),source=RSS)
        stats = self.step({RSS:r})["metrics"]
        row = stats["sources"][RSS.id]
        self.assertEqual((row["found"],row["accepted"],row["rejected"]),(4,1,3))
        self.assertEqual(row["rejection_reasons"],{"MISSING_FIELD":1,"INVALID_LINK":1,"DUPLICATE":1})
        self.assertFalse(row["complete"])
        self.assertEqual(stats["classification"]["listing_duplicates"],1)
        self.assertEqual(stats["classification"]["before"]["total_materials"],1)

    def test_interrupted(self):
        stats = self.step({A:mon.Result(error="BUDGET",requests=1,attempted=mon.stamp(T)),
                           B:mon.Result(error="BUDGET")})["metrics"]
        self.assertEqual((stats["skipped"],stats["interrupted"]),(1,1))
        row = stats["sources"][A.id]
        self.assertEqual(row["phase"],"INTERRUPTED")
        self.assertIsNone(row["duration_ms"])
        self.assertIsNone(row["body_bytes"])
        self.assertEqual(stats["sources"][B.id]["phase"],"NOT_STARTED")

    def test_change_and_cache(self):
        info = self.step({RSS:success(self.post)})["metrics"]["articles"]["suspilne"]
        self.assertNotEqual(info["before"]["categories"],info["after"]["categories"])
        self.assertIn("volyn",info["after"]["regions"])
        self.assertEqual(info["addition"],"TEXT")
        self.assertEqual(info["body_bytes"],len(PAGE.encode()))
        out = self.step({RSS:success(self.post)},15)["metrics"]
        self.assertEqual(out["articles"]["suspilne"]["cached"],1)
        self.assertEqual(out["classification"]["duplicates"],1)
        self.assertEqual(out["storage"]["versions"],1)
        self.reader.assert_called_once()

    def test_no_info(self):
        self.reader.return_value = ("<p>Інші новини</p>",1,0,200,25)
        info = self.step({RSS:success(self.post)})["metrics"]["articles"]["suspilne"]
        self.assertEqual(info["result"],"NO_INFO")
        self.assertEqual(info["before"],info["after"])
        self.assertIsNone(info["addition"])

    def test_attribution(self):
        text = '<p>Про це повідомило <a href="https://t.me/energyofukraine/8557">Міненерго</a></p>'
        for i,page in enumerate((text,text+PAGE)):
            self.reader.return_value = (page,1,0,200,len(page.encode()))
            post = replace(self.post,text=self.post.text+str(i))
            info = self.step({RSS:success(post)},15*i)["metrics"]["articles"]["suspilne"]
            self.assertEqual(info["addition"],("ORIGIN","BOTH")[i])

    def test_limits(self):
        pairs = {RSS:success(self.post,replace(self.post,url=URL.replace("123","444"),message_id="2")),
                 HTML:success(replace(item(HTML),text="Без світла",url=HTML.url+"26/12/24/")),
                 KMU:success(replace(item(KMU),text="Без світла",url="https://www.kmu.gov.ua/news/test"))}
        info = self.step(pairs)["metrics"]["articles"]
        self.assertEqual(sum(x["attempts"] for x in info.values()),2)
        self.assertEqual(sum(x["deferred_count"] for x in info.values()),2)
        self.assertEqual(self.reader.call_count,2)

    def test_cooldown(self):
        self.reader.return_value = ("",1,0,403,0)
        first = self.step({RSS:success(self.post)})["metrics"]
        self.assertEqual(first["sources"][RSS.id]["http"],200)
        info = first["articles"]["suspilne"]
        self.assertEqual((info["http"],info["cooldown_s"]),(403,3600))
        info = self.step({RSS:success(self.post)},15)["metrics"]["articles"]["suspilne"]
        self.assertEqual(info["remaining_s"],2700)
        self.assertEqual(info["deferred"],{"COOLDOWN":1})
        self.reader.assert_called_once()

    def test_retry_after_article(self):
        self.reader.return_value = ("",1,7200,429,0)
        out = self.step({RSS:success(self.post)})["metrics"]
        self.assertIsNone(out["sources"][RSS.id]["retry_after_s"])
        self.assertEqual(out["articles"]["suspilne"]["retry_after_s"],7200)
        self.assertFalse(self.step({RSS:success(self.post)},60)["checked"])

    def test_categories(self):
        m = replace(item(A),text="Через обстріл знеструмлено будинки. Через удар знеструмлено місто")
        cl = self.step({A:success(m)})["metrics"]["classification"]
        self.assertEqual(cl["before"]["materials"]["DAMAGE_OUTAGE"],1)
        self.assertEqual(cl["before"]["events"]["DAMAGE_OUTAGE"],2)
        self.assertEqual(cl["before"]["geography"]["unknown"],2)
        self.assertEqual(cl["after"]["total_materials"],0)

    def test_evidence_and_sizes(self):
        m = msg(publisher=A.publisher)
        out = self.step({A:success(m)})
        self.assertEqual(out["status"]["mode"]["value"],"ACTIVE")
        self.assertIn("mode",out["metrics"]["classification"]["status_changes"])
        sizes = out["metrics"]["storage"]
        raw = transfer.bundle(self.folder)
        self.assertEqual((sizes["records"],sizes["revisions"],sizes["protected"]),(1,0,1))
        self.assertEqual(sizes["json_bytes"],len(raw))
        self.assertEqual(sizes["gzip_bytes"],len(gzip.compress(raw,mtime=0)))
        self.assertEqual(sizes["base64_bytes"],len(base64.b64encode(gzip.compress(raw,mtime=0))))
        self.assertNotIn(b"duration_ms",raw)
        with TemporaryDirectory() as tmp:
            transfer.unpack(transfer.pack(raw),Path(tmp))
            self.assertEqual(transfer.bundle(Path(tmp)),raw)
        other = self.step({A:success(replace(m,text=m.text+" сьогодні"))},5)["metrics"]
        self.assertEqual(other["classification"]["revisions"],1)
        self.assertEqual(other["storage"]["revisions"],1)

    def test_summary_and_privacy(self):
        sentinel = "PRIVATE_DATA_123"
        m = replace(self.post,text=self.post.text+sentinel,url=URL+"?token="+sentinel)
        r = self.poll(response(403))
        r.detail = "Bearer "+sentinel
        out = self.step({RSS:success(m),A:r})
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"summary.md"
            with patch.dict(os.environ,GITHUB_STEP_SUMMARY=str(path)):
                report.write_summary(os.environ["GITHUB_STEP_SUMMARY"],out)
            summary = path.read_text(encoding="utf8")
            self.assertEqual(summary.count("### "),7)
            self.assertIn("403",summary)
            for secret in (sentinel,"Bearer ","?token=","https://",self.post.text):
                self.assertNotIn(secret,summary+json.dumps(out,ensure_ascii=False))
        self.reader.assert_not_called()

    def test_report_failure_does_not_change_state(self):
        with patch.object(report,"collect",side_effect=ValueError("private")):
            out = self.step_without_report()
        self.assertNotIn("private",json.dumps(out))
        self.assertEqual(store.read(self.folder)[0]["history"]["status"],out["status"])

    def step_without_report(self):
        return mon.cycle(self.folder,enabled=True,initialize=True,entries=[A],now=T,
                         run=lambda *_:{A.id:success(msg(publisher=A.publisher))})

    def test_cli_summary_not_due(self):
        # Use a recent isolated checkpoint. No pending sources and no network.
        now = datetime.now(timezone.utc)
        initial = mon.cycle(self.folder,enabled=True,initialize=True,entries=ALL,now=now,
                            run=lambda pending,_:{s.id:success(item(s)) for s in pending})
        self.assertEqual(initial["metrics"]["completed"],8)
        raw = transfer.bundle(self.folder)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"summary.md"
            stdout = io.TextIOWrapper(io.BytesIO(),encoding="utf8")
            with (patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(path),EMERGENCY_MONITOR_ENABLED="true"),
                  patch.object(sys,"argv",["emergency_monitor.py","--folder",str(self.folder)]),
                  patch.object(sys,"stdout",stdout),
                  patch("signal.alarm",create=True),patch("signal.signal"),
                  patch("multiprocessing.get_context",side_effect=AssertionError),
                  self.assertRaises(SystemExit)):
                runpy.run_path(mon.__file__,run_name="__main__")
            stdout.flush()
            data = json.loads(stdout.buffer.getvalue().decode().splitlines()[-1])
            self.assertEqual(data["metrics"]["not_due"],8)
            self.assertEqual(data["metrics"]["requests"],0)
            self.assertEqual(path.read_text(encoding="utf8").count("### "),7)
            self.assertEqual(transfer.bundle(self.folder),raw)

    def test_reprint(self):
        m = replace(msg(8557,publisher=A.publisher),url="https://t.me/energyofukraine/8557")
        copy = replace(item(RSS),text=m.text,original_url=m.url,original_id="8557",
                       original_publisher=m.publisher,url=URL)
        stats = self.step({A:success(m),RSS:success(copy)})["metrics"]
        cl = stats["classification"]
        self.assertEqual(cl["before"]["total_materials"],2)
        self.assertEqual(cl["after"]["total_materials"],1)
        self.assertEqual(cl["reprints"],1)
        self.assertEqual(stats["storage"]["groups"],1)
        self.assertEqual(stats["storage"]["protected"],1)

    def test_conflicting_sources(self):
        one = msg(publisher=A.publisher)
        two = msg(2,"На Волині ГАВ скасовано",publisher=B.publisher)
        data = self.step({A:success(one),B:success(two)})["metrics"]
        self.assertEqual(data["storage"]["conflicts"],1)
        self.assertEqual(data["classification"]["conflicting_materials"],2)

    def test_network_after_http(self):
        result = self.poll(response(500),requests.Timeout("secret_value"))
        stats = self.step({A:result})["metrics"]
        self.assertEqual(stats["sources"][A.id]["error"],"NETWORK")
        self.assertIsNone(stats["sources"][A.id]["http"])
        self.assertEqual([x["http"] for x in stats["sources"][A.id]["attempts"]],[500,None])

    def test_partial_worker_progress(self):
        counters = [0]*6
        with (patch.object(mon,"counters",counters,create=True),
              patch.object(mon.adapters,"fetch",side_effect=lambda url,get,strict_retry:
                           b"".join(get(url).iter_content()).decode()),
              patch.object(mon,"poll",wraps=mon.poll) as worker):
            original = worker._mock_wraps
            worker.side_effect = lambda s,trace:original(s,Mock(return_value=body(POST)),trace)
            mon.timed_worker(worker,A,0,float("inf"))
        self.assertEqual(counters[4:],[200,len(POST.encode())])

    def test_schedule_guard(self):
        stats = self.step({A:success(item(A))})["metrics"]
        row = stats["sources"][A.id]
        self.assertEqual(row["next_allowed"],mon.stamp(T+timedelta(minutes=5)))
        self.assertEqual(row["next_attempt"],mon.stamp(T+timedelta(seconds=270)))

    def test_reader_exception(self):
        self.reader.side_effect = requests.Timeout("https://private.local/?token=private")
        out = self.step({RSS:success(self.post)})
        info = out["metrics"]["articles"][RSS.publisher]
        self.assertIsNone(info["http"])
        self.assertIsNone(info["attempts"])
        self.assertIsNone(info["body_bytes"])
        self.assertNotIn("private",json.dumps(out))
