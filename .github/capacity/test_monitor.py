import unittest
from unittest.mock import Mock,patch
from datetime import datetime,timedelta
import monitor as m


class CapacityTests(unittest.TestCase):
    def test_production_analytics(self):
        now=datetime(2026,12,13,0,5,tzinfo=m.UTC)
        project={"result":{"production_script_name":"pages-worker--123-production","uses_functions":True}}
        group=[{"sum":{"requests":11000,"errors":30}}]
        analytics={"data":{"viewer":{"accounts":[{"hour":group,"week":group,"rolling":group}]}}}
        with patch.object(m,"read",side_effect=[project,analytics]) as read:
            result=m.pages(now,"test")
            self.assertEqual(result["today"],0)
            self.assertIn('pages-worker--123-production',read.call_args.args[2])
            self.assertEqual(m.evaluate(result,None),["warning-functions-hour"])
        with patch.object(m,"read",side_effect=[project,{"errors":[{}]}]):
            with self.assertRaises(RuntimeError):
                m.pages(now,"test")

    def test_account_peak_and_unknown_recovery(self):
        now = datetime(2026, 12, 27, 4, 5, tzinfo=m.UTC)
        def row(hour, minute, requests):
            return {"dimensions": {"datetimeFiveMinutes": f"2026-12-27T{hour:02}:{minute:02}:00Z"},
                    "sum": {"requests": requests}}
        account = {"pagesBins": [row(1, n, 3000) for n in range(0, 60, 5)],
                   "workersBins": [row(1, 0, 272), row(3, 55, 120)],
                   "pagesDay": [{"sum": {"requests": 65000}}],
                   "workersDay": [{"sum": {"requests": 1000}}]}
        with patch.object(m, "read", return_value={"data": {"viewer": {"accounts": [account]}}}):
            quota = m.account_usage(now, "test")
        self.assertEqual((quota["today"], quota["peakHour"], quota["latestHour"]),
                         (66000, 36272, 120))
        self.assertEqual(m.transitions(["unknown-account-quota"], ["critical-account-quota-peak"])["cleared"], [])

    def test_paginated_inventory(self):
        now=datetime.now(m.UTC)
        client=Mock()
        client.get_paginator.return_value.paginate.return_value=[
            {"Contents":[{"Key":"active","Size":10,"LastModified":now}]},
            {"Contents":[{"Key":"old","Size":30,"LastModified":now-timedelta(days=2)}]}]
        result=m.inventory(client,"prefix",{"active","missing"},now)
        self.assertEqual(result,dict(bytes=40,objects=2,history=30,historyObjects=1,
                                     added24h=10,added7d=40,missing=1))
        self.assertEqual(m.evaluate(None,{"site":result}),["critical-missing-site"])

    def test_threshold_and_recovery(self):
        normal=dict(today=1000,hour=100,errors=0,rolling=1000,median=500)
        baseline={"site":dict(history=0,added24h=0,added7d=0,missing=0)}
        self.assertEqual(m.evaluate(normal,baseline),[])
        traffic=dict(normal,today=90000,hour=11000,errors=600,rolling=92000)
        usage={"site":dict(baseline["site"],history=1024*m.MIB,added24h=512*m.MIB)}
        self.assertEqual(set(m.evaluate(traffic,usage,baseline)),{
            "critical-functions-day","critical-functions-24h","warning-functions-hour","critical-functions-surge",
            "critical-functions-errors","warning-r2-history","critical-r2-new-24h",
            "critical-r2-history-growth"})
        self.assertEqual(m.evaluate(normal,baseline,usage),[])

    def test_dedup_escalation_missing_readings_recovery(self):
        warning=["warning-r2-history"]
        self.assertEqual(m.transitions(warning,[])["new"],warning)
        self.assertFalse(m.transitions(warning,warning)["new"])
        critical=["critical-r2-history"]
        self.assertEqual(m.transitions(critical,warning)["upgraded"],critical)
        self.assertFalse(m.transitions(critical,warning)["cleared"])
        self.assertEqual(m.transitions(warning,critical)["downgraded"],warning)
        self.assertFalse(m.transitions(warning,critical)["new"])
        last={"at":"t0","groups":{"site":{"history":10}}}
        failed={"at":"t1","groups":None,"lastInventory":m.last_inventory(last)}
        self.assertEqual(m.last_inventory(failed),last)
        unknown=m.transitions(["unknown-r2"],critical)
        self.assertFalse(unknown["cleared"])
        self.assertEqual(m.transitions([],unknown["active"])["cleared"],critical+["unknown-r2"])
