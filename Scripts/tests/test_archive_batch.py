import importlib.util
from datetime import datetime,timedelta
from pathlib import Path
import tempfile
import json
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("batches",Path(__file__).resolve().parents[2]/".github/maintenance/batches.py")
batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch)
NOW=datetime(2026,12,18,14,10,tzinfo=batch.CST)


def entry(kind, minutes):
    message = "Rebuild derived indexes" if not kind else batch.PREFIX+"fixture\n\nArchive-Batch: "+kind
    return {"sha":"a"*40,"commit":{"message":message,"committer":{"date":(NOW-timedelta(minutes=minutes)).isoformat()}}}


class ArchiveBatchTests(unittest.TestCase):
    def test_main_writers_share_a_non_cancelling_queue(self):
        import yaml
        folder = Path(__file__).resolve().parents[2]/".github/workflows"
        for name in ("ingest-local-data", "rebuild-indexes"):
            config = yaml.safe_load((folder/(name+".yml")).read_text())
            self.assertEqual(config["concurrency"], {
                "group":"ingest-local-data","cancel-in-progress":False,"queue":"max"
            })

    def test_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            path="data/generated/chess-results-event-details/tnr1234.json"
            file=root/path
            file.parent.mkdir(parents=True)
            def classify(day):
                file.write_text(json.dumps({"dateEnd":day,"captureStatus":"complete"}))
                return batch.classify([path,batch.MANIFEST],NOW.date(),root)
            self.assertEqual(classify("2026-12-18"),"immediate")
            self.assertEqual(classify("2026-12-17"),"recent")
            self.assertEqual(classify("2026-10-01"),"history")
            self.assertEqual(batch.classify([path,"docs/data/registry/players.json"],NOW.date(),root),"immediate")
            self.assertEqual(classify(None),"immediate")
            self.assertEqual(batch.classify([batch.MANIFEST],NOW.date(),root),"noop")

    def test_window(self):
        base=entry(None,720)
        self.assertEqual(batch.plan([entry("history",5),base],NOW)["action"],"wait")
        self.assertEqual(batch.plan([entry("history",15),entry("history",180),base],NOW)["count"],2)
        self.assertEqual(batch.plan([entry("history",15),base],NOW)["action"],"dispatch")
        self.assertEqual(batch.plan([entry("recent",29),base],NOW)["action"],"wait")
        self.assertEqual(batch.plan([entry("recent",30),base],NOW)["action"],"dispatch")
        self.assertEqual(batch.plan([entry("noop",1),base],NOW)["action"],"empty")
        self.assertEqual(batch.plan([base,entry("history",800)],NOW)["action"],"empty")
        self.assertEqual(batch.due("history",NOW),NOW.replace(hour=2,minute=0)+timedelta(days=1))
        with self.assertRaises(RuntimeError):
            batch.plan([entry("recent",30)],NOW)

    def test_busy(self):
        with patch.object(batch,"api",side_effect=[[entry("history",200),entry(None,300)],{"workflow_runs":[{"status":"queued"}]}]):
            self.assertEqual(batch.check(NOW)["action"],"busy")
