from datetime import datetime,timezone,timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
from botocore.exceptions import ClientError

import audit
import cleanup


class Retention(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.old=(self.now-timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.live={audit.key_for(group,audit.sha(group.encode())) for group in audit.PREFIXES}
        self.keys={k:[10,"etag",self.old] for k in self.live}
        self.body=b'[Event "fixture"]\n'
        self.key=audit.key_for("event",audit.sha(self.body))
        self.row=[len(self.body),"etag",self.old]
        self.keys[self.key]=self.row

    def test_references_grace_and_candidates(self):
        summary,eligible=audit.classify(self.keys,self.live,self.live,self.now)
        self.assertEqual(eligible,{self.key:self.row})
        self.assertEqual(summary["event"]["eligible"],[1,len(self.body)])
        for pins in (self.live|{self.key},set(self.keys)):
            self.assertFalse(audit.classify(self.keys,self.live,pins,self.now)[1])
        self.row[2]=(self.now-timedelta(days=29)).isoformat()
        self.assertFalse(audit.classify(self.keys,self.live,self.live,self.now)[1])

    def test_fail_closed(self):
        with self.assertRaises(ValueError):
            audit.classify(self.keys,self.live,self.live|{"missing"},self.now)
        self.keys[self.key+"-wrong"]=self.row
        with self.assertRaises(ValueError):
            audit.classify(self.keys,self.live,self.live,self.now)
        with self.assertRaises(ValueError):
            cleanup.verify_body(self.key,self.body[::-1],self.row)

    def test_backup_restore_and_tampering(self):
        cloud=Mock()
        item=dict(key=self.key,size=self.row[0],etag="etag",last_modified=self.old,
                  http_metadata=dict(contentType="application/x-chess-pgn",cacheControl="immutable"))
        cloud.read.return_value={"result":[item]}
        response=cloud.client.get.return_value
        response.headers={"etag":'"etag"'}
        response.content=self.body
        plan={"candidates":{self.key:self.row}}
        digest=audit.fingerprint(plan)
        with tempfile.TemporaryDirectory() as tmp:
            folder=Path(tmp)/"recovery"
            cleanup.backup(cloud,plan,folder)
            with patch.dict(os.environ,dict(R2_BUCKET=audit.BUCKET,R2_ENDPOINT="test",
                                             R2_ACCESS_KEY_ID="test",R2_SECRET_ACCESS_KEY="test")),patch("boto3.client") as create:
                client=create.return_value
                client.get_object.return_value={"Body":Mock(read=lambda:self.body)}
                cleanup.restore(folder,digest)
                self.assertEqual(client.put_object.call_args.kwargs["IfNoneMatch"],"*")
                client.put_object.side_effect=ClientError({"ResponseMetadata":{"HTTPStatusCode":412}},"PutObject")
                cleanup.restore(folder,digest)
                client.get_object.return_value={"Body":Mock(read=lambda:b"corrupt")}
                with self.assertRaises(ValueError):
                    cleanup.restore(folder,digest)
            (folder/self.key).write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                cleanup.check_backup(folder,digest)
            cloud.client.delete.assert_not_called()

    def test_changed_release_blocks_cleanup(self):
        cloud=Mock()
        cloud.deployments.return_value={"live":"new"}
        with patch.object(cleanup.subprocess,"check_output",side_effect=["commit",b'[{"status":"completed"}]',b'[{"status":"completed"}]',b'[{"status":"completed"}]']),self.assertRaisesRegex(ValueError,"Rollback set changed"):
            cleanup.remove(cloud,{"commit":"commit","deploymentHash":"old"},None)
        cloud.client.delete.assert_not_called()
