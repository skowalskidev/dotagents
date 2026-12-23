#!/usr/bin/env python3
"""Count-only proposed policy on invented messages; no work data or native sends."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import agent_door as door
try:
    import quiet_reports as qr
except ModuleNotFoundError:
    qr=None

WORKER=dict(address='worker-fixture',parent='top-fixture',role='worker',scope='project',profile='fixture')
TOP=dict(address='top-fixture',parent='',role='orchestrator',scope='project',profile='fixture')


class QuietAudit(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(qr,'count-only quiet-report audit missing')
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        env=patch.dict(os.environ,AGENT_DOOR_STATE=str(self.root/'door'),AGENT_ORCHESTRATOR_LOG=str(self.root/'events.jsonl'))
        env.start();self.addCleanup(env.stop);self.rules=door.table()

    def call(self,args):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):code=qr.main(args)
        return code,out.getvalue(),err.getvalue()

    def test_off_audit_never_holds_even_with_a_planted_true_switch(self):
        self.assertEqual(self.rules.get('quiet_reports'),dict(enabled=False,mode='count-only'))
        for enabled in (False,True):
            self.rules['quiet_reports']['enabled']=enabled
            for role in ('worker','sub-orchestrator'):
                row=qr.audit('progress',dict(WORKER,role=role),TOP,2400,0,self.rules)
                self.assertEqual((row['decision'],row['actual_held'],row['minutes']),(qr.HELD,False,40))
            for kind in (*[k for k,v in self.rules['kinds'].items() if not v['routine']],'unknown'):
                self.assertEqual(qr.audit(kind,WORKER,TOP,0,rules=self.rules)['decision'],qr.THROUGH,kind)

    def test_shared_catalog_drives_labels_priority_and_routine_without_copies(self):
        self.rules['kinds']['progress']['labels']=['TICK']
        self.assertEqual(door.message_kind('TICK: made-up update',self.rules),'progress')
        self.assertEqual(qr.audit('progress',WORKER,TOP,0,rules=self.rules)['decision'],qr.HELD)
        self.rules['kinds']['progress']['routine']=False
        self.assertEqual(qr.audit('progress',WORKER,TOP,0,rules=self.rules)['decision'],qr.THROUGH)
        kind=door.message_kind('PROGRESS: fixture\nRISK: fixture',self.rules)
        self.assertEqual(kind,'risk');self.assertEqual(qr.audit(kind,WORKER,TOP,0,rules=self.rules)['decision'],qr.THROUGH)

    def test_peers_unknown_and_unrelated_profiles_go_through(self):
        for recipient in (dict(TOP,address='peer',role='worker'),dict(TOP,address='elsewhere',profile='other'),{}):
            self.assertEqual(qr.audit('progress',WORKER,recipient,0,rules=self.rules)['decision'],qr.THROUGH)
        self.assertEqual(qr.audit('progress',{},TOP,0,rules=self.rules)['decision'],qr.THROUGH)
        self.assertEqual(qr.audit('progress',dict(WORKER,scope='config',parent='old-top'),dict(TOP,profile='home'),0,rules=self.rules)['decision'],qr.HELD)

    def test_invalid_or_absent_time_stays_unknown_not_zero(self):
        for at,source in ((1,None),(1,2),(True,0),(1,False),(1,'0'),(float('nan'),0),(1,float('inf'))):
            self.assertIsNone(qr.audit('done',WORKER,TOP,at,source,self.rules)['minutes'])
        row=qr.audit('done',WORKER,TOP,600,0,self.rules)
        self.assertEqual((row['minutes'],row['actual_held']),(10,False))
        summary,=qr.summarize([dict(kind='done',**qr.audit('done',WORKER,TOP,1,rules=self.rules))])
        self.assertEqual((summary['unknown_minutes'],summary['unknown_truth'],summary['minutes_late']),(1,1,None))

    def test_local_replay_keeps_all_rows_and_counts_late_and_misclassified_truth(self):
        private='PRIVATE INVENTED MESSAGE'
        source=self.root/'input.jsonl';target=self.root/'audit.jsonl'
        data=[dict(text='PROGRESS: '+private,sender=WORKER,recipient=TOP,at=3000,source_at=0,expected_kind='risk'),
              dict(text='RISK: '+private,sender=WORKER,recipient=TOP,at=2520,source_at=0,expected_kind='risk'),
              dict(text=private,sender=WORKER,recipient=TOP,at='PRIVATE INVALID TIME')]
        source.write_text(''.join(json.dumps(row)+'\n' for row in data))
        code,out,err=self.call(['replay','--file',str(source),'--output',str(target)])
        self.assertEqual((code,err),(0,''));rows=[json.loads(x) for x in target.read_text().splitlines()]
        self.assertEqual(len(rows),3);self.assertTrue(all(row['actual_held'] is False for row in rows))
        aggregate=json.loads(out);by={r['kind']:r for r in aggregate}
        self.assertEqual((by['progress']['must_know_would_hold'],by['risk']['late'],by['risk']['minutes_late']),(1,1,12))
        self.assertIsNone(rows[2]['at']);self.assertIsNone(by['unknown']['minutes_late'])
        self.assertEqual(target.stat().st_mode & 0o777,0o600)
        for value in (private,WORKER['address'],TOP['address'],'PRIVATE INVALID TIME'):
            self.assertNotIn(value,target.read_text()+out+err)
        self.assertTrue(all('text' not in row and 'sender' not in row and 'recipient' not in row for row in rows))
        event=json.loads((self.root/'events.jsonl').read_text().splitlines()[-1])
        self.assertEqual((event['t'],event['count_only'],event['actual_held'],event['messages']),('quiet-report-audit',True,0,3))
        with patch('orchestrator_log._append',side_effect=RuntimeError('fixture telemetry failure')):
            self.assertEqual(self.call(['replay','--file',str(source),'--output',str(self.root/'audit-again.jsonl')])[0],0)

    def test_empty_invalid_and_occupied_output_fail_without_overwriting(self):
        source=self.root/'PRIVATE INPUT.jsonl';target=self.root/'audit.jsonl'
        for content in ('','PRIVATE SECRET TEXT',json.dumps(dict(text='PROGRESS: invented',expected_kind='PRIVATE KIND'))):
            source.write_text(content)
            code,out,err=self.call(['replay','--file',str(source),'--output',str(target)])
            self.assertEqual((code,out),(1,''));self.assertFalse(target.exists());self.assertNotIn('PRIVATE',err)
        source.write_text(json.dumps(dict(text='PROGRESS: invented'))+'\n');target.write_text('keep existing')
        code,out,err=self.call(['replay','--file',str(source),'--output',str(target)])
        self.assertEqual((code,target.read_text()),(1,'keep existing'))

    def test_native_message_counter_records_audit_without_withholding(self):
        native={item['address']:dict(address=item['address'],parent=item['parent'],labels={k:item[k] for k in ('role','scope','profile')}) for item in (WORKER,TOP)}
        for enabled in (False,True):
            self.rules['quiet_reports']['enabled']=enabled
            with patch.object(door,'table',return_value=self.rules):
                self.assertEqual(door.check(TOP['address'],'PROGRESS: fixture private',WORKER['address'],native.get,now=3000,source_at=0),'')
        rows=door.rows(1,now=3000);self.assertEqual(len(rows),2)
        self.assertTrue(all(r.get('decision')==qr.HELD and r.get('minutes')==50 and r.get('actual_held') is False for r in rows))
        self.assertNotIn('fixture private',json.dumps(rows))
        with patch.object(qr,'audit',side_effect=RuntimeError('broken audit')):
            self.assertEqual(door.check(TOP['address'],'RISK: fixture',WORKER['address'],native.get),'')
        self.assertTrue(door.rows(1)[0]['audit_unavailable'])

    def test_report_sanitizes_legacy_metadata_and_marks_missing_source(self):
        self.assertEqual(self.call(['report'])[0],1)
        folder=door.state_dir();folder.mkdir()
        (folder/'messages.jsonl').write_text(json.dumps(dict(at=__import__('time').time(),kind='PRIVATE OLD TEXT',decision='PRIVATE DECISION',text='PRIVATE BODY'))+'\n')
        code,out,err=self.call(['report']);self.assertEqual((code,err),(0,''));self.assertNotIn('PRIVATE',out)
        row,=json.loads(out)
        self.assertEqual((row['kind'],row['decision'],row['unobserved_audit'],row['unknown_minutes']),('unknown','unobserved_audit',1,1))


if __name__=='__main__':unittest.main()
