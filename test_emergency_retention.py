"""Offline retention and checkpoint invariants."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

import emergency_articles as articles
import emergency_history as h
import emergency_monitor as mon
import emergency_store as store
import emergency_transfer as transfer
from test_emergency_fixes import fixture, synthetic, URLS
from test_emergency_history import T, msg, CANCEL
from test_emergency_monitor import A, RSS, item, success

DAY = timedelta(days=1)
EPS = timedelta(microseconds=1)


def project(m):
    return mon.public_message(m, m.revision)


class Retention(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.state = fixture()
        self.db = self.state["history"]
        self.health = self.state["health"][A.id]
        self.old = msg(42, "Службове оголошення")

    def prune(self, when):
        before = deepcopy(self.db["status"])
        stats = mon.cleanup(self.state, self.folder, when)
        self.assertEqual(before, self.db["status"])
        store.validate(self.state)
        return stats

    def compact(self):
        h.advance(self.db, [self.old], T, project=project)
        self.assertEqual(self.prune(T+7*DAY)["publications"], 0)
        self.assertEqual(self.prune(T+7*DAY+EPS)["publications"], 1)
        self.assertNotIn(self.old.text, json.dumps(self.db, ensure_ascii=False))

    def test_boundaries_and_idempotence(self):
        self.compact()
        self.assertFalse(self.prune(T+7*DAY+EPS)["changed"])
        self.assertEqual(self.prune(T+30*DAY)["dedup"], 0)
        stats = self.prune(T+30*DAY+EPS)
        self.assertEqual((stats["dedup"], stats["changes"]), (1,1))
        self.assertTrue(self.db["status"]["mode"]["proof"])

    def test_compact_restart(self):
        self.compact()
        raw = store.serialize([self.state, []])
        transfer.unpack(transfer.pack(raw), self.folder)
        self.assertEqual(transfer.bundle(self.folder), raw)
        db = store.read(self.folder)[0]["history"]
        for m, kind in [(self.old, "SAME"), (replace(self.old, text=CANCEL, edited_at=T+8*DAY), "EDIT"),
                        (self.old, "OLDER_REVISION")]:
            out = h.advance(db, [m], T+8*DAY, project=project)
            self.assertEqual(out["log"][0][0], kind)
            self.assertFalse(out["new_events"] or out["potential_notifications"])
            self.assertEqual(out["status"]["mode"]["value"], "ACTIVE")

    def test_supplement(self):
        self.compact()
        m = replace(self.old, supplemented=True)
        for kind in ("SUPPLEMENT","SAME","SAME"):
            result = h.advance(self.db, [m], T+9*DAY, project=project)
            self.assertEqual(result["log"][0][0],kind)

    def test_return_after_month(self):
        self.compact()
        self.prune(T+31*DAY)
        for i in (32, 90, 365):
            out = h.advance(self.db, [replace(self.old,text=CANCEL)], T+i*DAY, project=project)
            self.assertEqual(out["log"][0][0],"UNVERIFIED_RETURN")
            self.assertFalse(out["new_events"] or out["potential_notifications"])

    def test_conflict(self):
        h.advance(self.db, [msg(2,CANCEL,publisher=A.publisher)], T, project=project)
        h.advance(self.db, [], T+365*DAY, project=project)
        mode = self.db["status"]["mode"]
        self.assertTrue(mode["conflict"] and mode["conflict_at"] and mode["stale"])
        self.assertGreaterEqual(len(set(mode["issues"]+mode["proof"])), 2)
        self.assertEqual(self.prune(T+366*DAY)["publications"],0)

    def test_revision_and_journal(self):
        m = msg(publisher=A.publisher)
        for i in range(3):
            h.advance(self.db,[replace(m,text=str(i),edited_at=T+(i+1)*EPS)],T+(i+1)*EPS,project=project)
        self.assertEqual(self.prune(T+7*DAY+EPS)["revisions"],0)
        self.assertEqual(self.prune(T+8*DAY)["revisions"],2)
        versions = self.db["records"][h.identity(m)]
        self.assertEqual(versions[0]["id"],self.db["changes"][0]["proof"][0])
        self.assertEqual(versions[-1]["message"]["text"],replace(m,text="2").revision)
        self.assertEqual(self.prune(T+365*DAY)["revisions"],0)

    def test_change_reference_only(self):
        h.advance(self.db,[msg(2,CANCEL,1,A.publisher)],T+timedelta(minutes=1),project=project)
        self.assertEqual(self.prune(T+30*DAY)["publications"],0)
        self.assertEqual(self.prune(T+30*DAY+EPS)["publications"],1)

    def test_group_chain_reverse(self):
        h.ingest(self.db,[replace(self.old,message_id=str(i)) for i in range(2,7)],T,[],project)
        rows = [v[-1] for v in self.db["records"].values()]
        for a,b in zip(rows,rows[1:]):
            a["group"] = b["id"]
        self.db["records"] = dict(reversed(list(self.db["records"].items())))
        self.assertEqual(self.prune(T+365*DAY)["protected"],6)

    def test_late_origin(self):
        primary = msg(14,publisher=A.publisher)
        copies = [replace(primary,message_id=str(i),original_id=str(i-1),
                          original_publisher=A.publisher,official=False) for i in (15,16)]
        h.advance(self.db,copies,T,project=project)
        h.advance(self.db,[primary],T+EPS,project=project)
        uid = self.db["records"][h.identity(primary)][-1]["id"]
        self.db["status"]["warning"]["issues"] = [uid]
        self.assertEqual(self.prune(T+90*DAY)["publications"],1)
        self.assertEqual(set(self.db["records"]), {h.identity(m) for m in [primary,*copies]})

    def test_clocks(self):
        until = h.stamp(T+90*DAY)
        self.health.update(article_meta=dict(last=h.stamp(T),until=until,denied=2),
                           next_attempt=until,retry_after=until,
                           articles={h.digest(1):["USEFUL",h.stamp(T)]})
        old = deepcopy(self.health)
        self.assertEqual(self.prune(T+7*DAY)["cache"],0)
        self.assertEqual(self.prune(T+7*DAY+EPS)["cache"],1)
        self.assertEqual(self.health,dict(old,articles={}))
        self.assertFalse(mon.due(A,self.health,T+89*DAY))

    def test_cache_403_429(self):
        m = replace(item(RSS),text="Без світла",url=URLS[RSS])
        for code in (403,429):
            reader = Mock(return_value=("",1,0,code,0))
            for minute in (0,5):
                result = success(m)
                now = T+timedelta(minutes=minute)
                articles.supplement([RSS],{RSS.id:result},self.state,time.monotonic()+20,reader,now=now)
                self.state["health"][RSS.id] = mon.update(RSS,self.state["health"].get(RSS.id,{}),result,now)
                self.prune(now)
            reader.assert_called_once()
            del self.state["health"][RSS.id]

    def test_cache_hit_and_expiry(self):
        m = replace(item(RSS),text="Без світла",url=URLS[RSS])
        reader = Mock(return_value=("<p>Інші новини</p>",1,0,200,25))
        for days in (0,6,7,8,31):
            now = T+days*DAY
            result = success(m)
            articles.supplement([RSS],{RSS.id:result},self.state,time.monotonic()+20,reader,now=now)
            self.state["health"][RSS.id] = mon.update(RSS,self.state["health"].get(RSS.id,{}),result,now)
            self.assertEqual(len(result.articles),int(days<=7))
        reader.assert_called_once()

    def legacy(self):
        self.db.pop("dedup")
        self.db["schema_version"] = 1
        self.health["articles"] = {h.digest(i):v for i,v in enumerate([True,False,"NO_INFO","USEFUL"])}
        store.save(self.folder,self.state,None)

    def idle(self):
        return mon.cycle(self.folder,enabled=True,entries=[A],now=T+EPS,
                         run=Mock(side_effect=AssertionError),reader=Mock(side_effect=AssertionError))

    def test_migrate_not_due(self):
        self.legacy()
        before = store.read(self.folder)[0]
        self.assertEqual(before,self.state)
        out = self.idle()
        self.assertEqual(out["metrics"]["cleanup"]["cache"],4)
        self.assertEqual(out["status"],self.db["status"])
        self.assertFalse(out["checked"] or out["diagnostics"])
        with patch.object(mon,"save",side_effect=AssertionError):
            self.assertEqual(self.idle()["metrics"]["snapshot"],"NOT_WRITTEN")
        self.assertEqual(store.read(self.folder)[0]["history"]["schema_version"],2)

    def test_failed_migration_and_repair(self):
        self.legacy()
        atomic = store.atomic
        def fail(p,b):
            if p.name=="HEAD.json":
                raise OSError
            atomic(p,b)
        with patch.object(store,"atomic",fail):
            self.assertEqual(self.idle()["error"],"SAVE_FAILED")
        self.assertEqual(store.read(self.folder)[0],self.state)
        self.idle()
        (self.folder/"state.json").write_bytes(b"invalid")
        self.assertEqual(self.idle()["status"],self.db["status"])
        self.assertFalse(store.read(self.folder)[2])

    def test_unavailable(self):
        self.health["articles"] = {h.digest(1):["NO_INFO",h.stamp(T)]}
        store.save(self.folder,self.state,None)
        for days,partial in [(8,False),(17,True)]:
            def run(entries,end):
                return {s.id:success(item(s)) if partial and s==RSS else mon.Result(error="NETWORK") for s in entries}
            out = mon.cycle(self.folder,enabled=True,entries=[A,RSS],now=T+days*DAY,run=run)
            self.assertEqual(out["status"]["mode"]["value"],"ACTIVE")
            self.assertEqual(out["metrics"]["cleanup"]["cache"],int(not partial))

    def test_journals(self):
        self.state["journal"] = [dict(at=h.stamp(T),kind="GAP",detail="GAP",source=A.id)]
        for i in range(40):
            mon.fault(self.folder,["BUDGET","SAVE_FAILED"][i%2],T)
        self.assertEqual(len(json.loads((self.folder/"faults.json").read_bytes())),30)
        self.assertEqual(self.prune(T+30*DAY)["faults"],0)
        stats = self.prune(T+30*DAY+EPS)
        self.assertEqual((stats["diagnostics"],stats["faults"]),(1,30))

    def test_limits(self):
        raw = synthetic(transfer.MAX_JSON,False)
        self.assertEqual(transfer.restore(transfer.pack(raw)),raw)
        for data in [raw+b" ",synthetic(700000,True)]:
            with self.assertRaises(ValueError):
                transfer.pack(data)

    def test_bad_compact(self):
        self.compact()
        raw = next(iter(self.db["dedup"].values()))[0]
        for pos, value in [(0,"raw text"),(1,"yesterday"),(4,1),(5,"url"),(6,["OTHER_EVENT"])]:
            old = raw[pos]
            raw[pos] = value
            with self.assertRaises(ValueError):
                store.validate(self.state)
            raw[pos] = old

    def test_missing_group(self):
        h.ingest(self.db,[self.old],T,[],project)
        self.db["records"][h.identity(self.old)][0]["group"] = h.digest("unknown")
        stats = self.prune(T+100*DAY)
        self.assertEqual(stats["reasons"]["missing_group"],1)
        self.assertEqual(stats["publications"],0)

    def test_capacity_cache(self):
        m = replace(item(RSS),text="Без світла",url=URLS[RSS])
        cache = {h.digest(i):["NO_INFO",h.stamp(T)] for i in range(256)}
        old = mon.update(RSS,{},success(m),T)
        old["articles"] = cache
        self.state["health"][RSS.id] = old
        reader = Mock(return_value=("<p>Інші новини</p>",1,0,200,25))
        result = success(m)
        articles.supplement([RSS],{RSS.id:result},self.state,time.monotonic()+20,reader,now=T+DAY)
        self.assertEqual(len(result.articles),256)
        self.assertNotIn(h.digest(0),result.articles)
        self.assertEqual(result.expired_cache,1)

    def test_legacy_history_file(self):
        self.legacy()
        path = self.folder/"offline"
        h._save(path,self.db)
        self.assertEqual(h.load(path),self.db)
        h.process(path,[],T+9*DAY)
        migrated = h.load(path)
        self.assertEqual(migrated["schema_version"],2)
        self.assertEqual(migrated["status"]["mode"]["proof"],self.db["status"]["mode"]["proof"])

    def test_compact_origin_update(self):
        self.compact()
        attributed = replace(self.old,original_id="7",original_publisher=A.publisher)
        for m,kind in [(attributed,"SUPPLEMENT"),(attributed,"SAME"),(self.old,"SAME")]:
            out = h.advance(self.db,[m],T+8*DAY,project=project)
            self.assertEqual(out["log"][0][0],kind)
            self.assertFalse(out["new_events"])
        self.assertEqual(len(next(iter(self.db["dedup"].values()))),2)
