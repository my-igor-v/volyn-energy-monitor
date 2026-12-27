"""Control cases for the isolated trial. No network or persistent fixtures."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

import emergency_articles as articles
import emergency_diagnostics as diag
import emergency_history as h
import emergency_monitor as mon
import emergency_store as store
import emergency_transfer as transfer
from test_emergency_fixes import fixture, URLS, synthetic
from test_emergency_history import ACTIVE, CANCEL, msg, T
from test_emergency_monitor import A, RSS, item, success

DAY = timedelta(days=1)
DAMAGE = "На Волині через обстріли знеструмлено частину споживачів"


def project(m):
    return mon.public_message(m, m.revision)


class Audit(TestCase):
    def setUp(self):
        self.db = h.initial()
        self.old = msg(87,"Оголошення")
        self.now = T+8*DAY
        self.step(T,self.old)
        self.step(self.now)
        self.assertFalse(self.db["records"])

    def step(self, when, *posts):
        out = h.advance(self.db,posts,when,project=project)
        h.validate(self.db)
        return out

    def test_fresh_damage_after_cleanup(self):
        for day in (8,30,90,365):
            with self.subTest(day=day):
                self.db = h.initial()
                self.step(T,self.old)
                when = T+day*DAY
                self.step(when)
                new = replace(self.old, text=DAMAGE, event_at=when, edited_at=when)
                out = self.step(when,new)
                self.assertTrue(out["review_required"])
                self.assertFalse(out["new_events"])
                self.assertEqual(out["status"]["damage"]["value"],"REPORTED")
                self.assertEqual(out["potential_notifications"],[("damage","UNKNOWN","REPORTED")])
                replay = self.step(when,new)
                self.assertFalse(replay["new_events"] or replay["potential_notifications"])
                self.assertEqual(len(self.db["changes"]),1)

    def test_explicit_time_in_text(self):
        date = self.now.strftime("%d.%m.%Y %H:%M")
        out = self.step(self.now,replace(self.old,text=DAMAGE+" "+date))
        self.assertEqual(out["status"]["damage"]["value"],"REPORTED")

    def test_old_mode_edit_needs_independent_confirmation(self):
        self.db = h.initial()
        self.step(T,msg())
        self.step(T+DAY,msg(2,ACTIVE+" 2",1440))
        when = T+32*DAY
        self.step(when)
        edit = replace(msg(),text=CANCEL,event_at=when,edited_at=when)
        out = self.step(when,edit)
        self.assertTrue(out["status"]["mode"]["issues"])
        self.assertTrue(out["review_required"])
        self.assertEqual(out["status"]["mode"]["value"],"ACTIVE")
        self.assertFalse(out["potential_notifications"] or out["new_events"])
        out = self.step(when+DAY,msg(3,CANCEL,33*1440))
        self.assertEqual(out["potential_notifications"],[("mode","ACTIVE","INACTIVE")])

    def test_republished_id(self):
        for text in [self.old.text, ACTIVE, CANCEL]:
            out = self.step(self.now,replace(self.old,text=text,published_at=self.now))
            self.assertTrue(out["review_required"])
            self.assertFalse(out["new_events"] or out["potential_notifications"])
            self.assertEqual(out["status"]["mode"]["value"],"UNKNOWN")

    def test_reused_listing_with_new_date(self):
        state = fixture()
        old = replace(item(RSS), text=DAMAGE, url=URLS[RSS], supplemented=True)
        h.advance(state["history"],[old],T,project=project)
        new = replace(old,published_at=self.now,supplemented=False)
        result = success(new)
        out,_ = mon.apply_cycle(state,[RSS],{RSS.id:result},self.now)
        self.assertTrue(out["review_required"])
        self.assertFalse(out["new_events"])
        self.assertEqual(result.reused,0)

    def test_edited_at_not_event_time(self):
        out = self.step(self.now,replace(self.old,text=DAMAGE,edited_at=self.now))
        self.assertTrue(out["review_required"])
        self.assertEqual(out["status"]["damage"]["value"],"UNKNOWN")
        self.assertIn("COMPACT_ONLY",out["log"][0])

    def test_supplement_attribution(self):
        extra = replace(self.old,original_id="17",original_publisher=A.publisher,supplemented=True)
        out = self.step(self.now,extra)
        self.assertTrue(out["review_required"])
        self.assertEqual(out["log"][0][0],"SUPPLEMENT")
        self.assertFalse(self.step(self.now,extra)["review_required"])

    def test_late_primary_after_copy(self):
        db = h.initial()
        m = replace(msg(3),original_id="2",original_publisher=A.publisher,official=False)
        h.advance(db,[m],T,project=project)
        h.advance(db,[],self.now,project=project)
        self.assertFalse(db["records"])
        late = msg(2,publisher=A.publisher)
        out = h.advance(db,[late],self.now,project=project)
        self.assertTrue(out["review_required"])
        self.assertFalse(out["new_events"])
        new = replace(late,message_id="4",published_at=self.now)
        out = h.advance(db,[new],self.now,project=project)
        self.assertEqual(out["status"]["mode"]["value"],"ACTIVE")

    def test_review_privacy(self):
        marker = "PRIVATE_SENTINEL"
        post = replace(self.old,text=DAMAGE+marker,url="https://private.invalid/"+marker,edited_at=self.now)
        out = self.step(self.now,post)
        data = json.dumps([diag.classification({},out,self.db),self.db["dedup"]],ensure_ascii=False)
        for value in (DAMAGE,marker,"private.invalid","https://","Traceback"):
            self.assertNotIn(value,data)

    def test_long_incomplete_conflict(self):
        self.db["status"]["warning"].update(conflict=True,conflict_at=h.stamp(T))
        h.ingest(self.db,[msg(i,str(i)) for i in range(100,200)],T,[],project)
        before = deepcopy(self.db["status"])
        for day in (30,90,365):
            stats = h.prune(self.db,T+day*DAY)
            self.assertEqual(stats["reasons"]["incomplete_conflict"],100)
            self.assertEqual(self.db["status"],before)
            self.assertEqual(len(self.db["records"]),100)


class Cache(TestCase):
    def setUp(self):
        self.post = replace(item(RSS),text="Без світла",url=URLS[RSS])
        self.state = {"health":{}}
        self.reader = Mock(return_value=("<p>Інші новини</p>",1,0,200,25))

    def fetch(self,m,now):
        result = success(m)
        articles.supplement([RSS],{RSS.id:result},self.state,monotonic()+15,self.reader,now=now)
        old = self.state["health"].get(RSS.id,{})
        self.state["health"][RSS.id] = mon.update(RSS,old,result,now)
        return result

    def test_marked_edits(self):
        when = T+8*DAY
        self.fetch(self.post,when)
        self.reader.assert_not_called()
        marked = replace(self.post,edited_at=when)
        self.fetch(marked,when)
        self.fetch(marked,when+timedelta(minutes=15))
        self.reader.assert_called_once()
        when += timedelta(minutes=30)
        self.fetch(replace(marked,edited_at=when),when)
        self.assertEqual(self.reader.call_count,2)

    def test_same_url_different_listing(self):
        for i,m in enumerate((self.post,replace(self.post,title="Волинь"),replace(self.post,text="Без світла район"))):
            now = T+i*timedelta(hours=1)
            self.assertEqual(self.fetch(m,now).outcomes["NO_INFO"],1)
            self.assertEqual(self.fetch(m,now).article_stats["cached"],1)
        self.assertEqual(self.reader.call_count,3)

    def test_useful_and_hidden_change(self):
        self.reader.return_value = ("<p>На Волині аварійні відключення</p>",1,0,200,42)
        self.assertEqual(self.fetch(self.post,T).outcomes["USEFUL"],1)
        self.reader.side_effect = AssertionError
        self.assertEqual(self.fetch(self.post,T+DAY).article_stats["cached"],1)
        self.assertEqual(self.fetch(replace(self.post,title="Новий заголовок"),T+8*DAY).article_stats["deferred"]["ARCHIVE"],1)
        self.reader.assert_called_once()


class Recovery(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.old = fixture()
        db = self.old["history"]
        db.pop("dedup")
        db["schema_version"] = 1
        until = h.stamp(T+60*DAY)
        self.old["health"][A.id].update(article_meta=dict(last=h.stamp(T),until=until,denied=2),
                                        retry_after=until,next_attempt=until)
        store.save(self.folder,self.old,None)

    def idle(self):
        return mon.cycle(self.folder,enabled=True,entries=[A],now=T+10*DAY,
                         run=Mock(side_effect=AssertionError),reader=Mock(side_effect=AssertionError))

    def test_migration_clocks_and_transfer(self):
        self.assertFalse(self.idle()["checked"])
        raw = transfer.bundle(self.folder)
        with TemporaryDirectory() as tmp:
            p = Path(tmp)
            transfer.unpack(transfer.pack(raw),p)
            state = store.read(p)[0]
            self.assertEqual(state["health"],self.old["health"])
            self.assertFalse(mon.due(A,state["health"][A.id],T+59*DAY))
            self.assertEqual(state["history"]["schema_version"],2)

    def test_cut_points(self):
        real = store.atomic
        for target in ("state.json","HEAD.json","backup.json"):
            with self.subTest(target=target):
                def crash(path,raw):
                    if path.name==target:
                        raise SystemExit
                    real(path,raw)
                with patch.object(store,"atomic",crash),self.assertRaises(SystemExit):
                    self.idle()
                state,_,_ = store.read(self.folder)
                self.assertEqual(state["history"]["schema_version"],2 if target=="backup.json" else 1)
                self.assertEqual(state["health"],self.old["health"])
                self.assertEqual(state["history"]["status"],self.old["history"]["status"])
                if target=="HEAD.json":
                    store.save(self.folder,self.old,store.read(self.folder)[1])
        self.idle()
        self.assertFalse(store.read(self.folder)[2])

    def test_cleanup_crash(self):
        with patch.object(h,"protected_rows",side_effect=SystemExit),self.assertRaises(SystemExit):
            self.idle()
        self.assertEqual(store.read(self.folder)[0],self.old)

    def test_fault_crash(self):
        mon.fault(self.folder,"BUDGET",T-31*DAY)
        before = transfer.bundle(self.folder)
        with patch.object(mon,"atomic",side_effect=SystemExit),self.assertRaises(SystemExit):
            self.idle()
        self.assertEqual(transfer.bundle(self.folder),before)
        self.idle()
        self.assertEqual(json.loads(transfer.bundle(self.folder))[1],[])

    def test_60s_boundary(self):
        for elapsed in (60.01,59.99):
            clock = [0.]
            def run(entries,end):
                clock[0] = elapsed
                return {A.id:success(item(A))}
            with patch.object(mon.time,"monotonic",side_effect=lambda:clock[0]):
                out = mon.cycle(self.folder,enabled=True,entries=[A],now=T+61*DAY,run=run,budget=60)
            if elapsed>=60:
                self.assertEqual(out["error"],"BUDGET")
                self.assertEqual(store.read(self.folder)[0],self.old)
            else:
                self.assertEqual(out["metrics"]["snapshot"],"SAVED")

    def test_warn_over_recovery(self):
        for n,limit in ((590000,"WARN"),(610000,"OVER"),(125000,"OK")):
            raw = synthetic(n,True)
            state = json.loads(raw)[0]
            self.assertEqual(diag.storage(state,self.folder)["limit"],limit)
            if limit=="OVER":
                with self.assertRaises(ValueError):
                    transfer.pack(raw)
            else:
                self.assertEqual(transfer.restore(transfer.pack(raw)),raw)

    def test_trial_modules(self):
        root = Path(__file__).parent
        trial = (root/"templates/emergency-trial.yml").read_text(encoding="utf8")
        modules = trial.split("python -B -m unittest ")[1].splitlines()[0].split()
        self.assertCountEqual(modules,[p.stem for p in root.glob("test_emergency*.py")])
        self.assertIn('test "$REVIEWED_SHA" = "$GITHUB_SHA"',trial)
        self.assertIn("default: fixtures",trial)
        self.assertIn("contents: read",trial)
        self.assertIn("timeout-minutes: 3",trial)
