#!/usr/bin/env python3
"""Native held-turn records remain; the last retired rule is still read in older chats."""
import json
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stop_blocks as sb
import orchestrator_log


class NativeStopCounts(unittest.TestCase):
    def test_only_his_own_paste_is_a_report(self):
        paste='fix Ran 3 stop hooks\nStop hook reported a problem\nReply to Simon’s message before ending this turn.'
        with tempfile.TemporaryDirectory() as folder, patch.object(sb,'STATE',Path(folder)), patch.dict(os.environ,AGENT_DELEGATED_WORKER='0'):
            for text in (paste,'<pasted_content id="a">\n'+paste+'\n</pasted_content>'):
                self.assertEqual(sb.report(dict(prompt=text,session_id='s1')),sb.NOTE)
            (Path(folder)/'reports.jsonl').unlink()
            for text in ('the stop hook works now','<hc from="t1">'+paste+'</hc>',
                         '<task-notification>'+paste+'</task-notification>','Another Claude session sent a message:\n'+paste,
                         '<agent-message from="w1">'+paste,sb.SUMMARY+'. '+paste):
                self.assertEqual(sb.report(dict(prompt=text)),'',text[:40])
                self.assertFalse((Path(folder)/'reports.jsonl').exists())
            self.assertEqual(sb.report(dict(prompt='Ran 3 stop hooks')),sb.UNKNOWN)
            with patch.dict(os.environ,AGENT_DELEGATED_WORKER='1'):
                self.assertEqual(sb.report(dict(prompt=paste)),'')

    def test_hook_is_quiet_in_a_worker_and_paced(self):
        import config_home
        with tempfile.TemporaryDirectory() as folder, patch.object(sb,'STATE',Path(folder)), patch.dict(os.environ,AGENT_DELEGATED_WORKER='0'), \
             patch.object(config_home,'is_home',return_value=(True,'test')), patch.object(sb,'check',return_value={}) as check, \
             patch.object(sb.config_events,'update',return_value=dict(complete=True)):
            sb.hook(dict(prompt='hi'))
            sb.hook(dict(prompt='hi'))
            self.assertEqual(check.call_count,1)
            before=sb.time.time()-60
            os.utime(Path(folder)/'last-pass',(before,before))
            (Path(folder)/'reports.jsonl').touch()
            sb.hook(dict(prompt='pasted'))
            self.assertEqual(check.call_count,2)
            with patch.dict(os.environ,AGENT_DELEGATED_WORKER='1'):
                sb.hook(dict(prompt='Stop hook reported a problem'))
            self.assertEqual(check.call_count,2)

    def test_outcomes(self):
        read=('old-read','Verify before answering','read','bin/obligations.py')
        reason='Verify before answering (rotate the production key) but this turn ran no read.'
        for tools,reply,want in ((0,'Your part: rotate the production key.','false'),
                                 (0,'Nothing changes. I confirmed that step last turn.','false'),
                                 (1,'Your part: rotate the production key.','true'),
                                 (0,'guess: rotate the production key.','true'),(0,'Nothing needed from you.','true'),(0,'','open')):
            self.assertEqual(sb.outcome(read,reason,'old reply',tools,reply),want)
        words=sb.RULES[0]
        for held,reply,want in (('Nothing new needed from you.','Nothing needed from you.','false'),
                                ('All merged.','Your part: reply yes to ship it.','true'),
                                ('Nothing broke.\nNot needed.\nIt suits you.','Nothing needed from you.','true')):
            self.assertEqual(sb.outcome(words,words[1],held,0,reply),want)

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder=Path(self.tmp.name)
        state=patch.object(sb,'STATE',self.folder/'counter')
        state.start()
        self.addCleanup(state.stop)

    def clock(self,day):
        return sb.time.mktime(sb.time.strptime(day+' 12:00:00','%Y-%m-%d %H:%M:%S'))

    def logs(self):
        log=self.folder/'events'
        log.mkdir(exist_ok=True)
        (log/'events-2026-12.jsonl').write_text('not empty; query is isolated below\n')
        return log

    def test_daily_counts_reuse_all_native_held_stop_rows_by_reason(self):
        state=self.logs()
        complete=dict(complete=True)
        self.assertIsNone(sb.daily_counts(self.clock('2026-12-29'),state,complete),'first run only records its start')
        self.assertIsNone(sb.daily_counts(self.clock('2026-12-30'),state,complete),'the old partial day never counts')
        midnight=sb.time.mktime(sb.time.strptime('2026-12-30','%Y-%m-%d'))
        stamp=sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(midnight+1))
        old=sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(midnight-1))
        rows=[dict(kind='hook_block',hook_event='Stop',ts=stamp,reason='Reply to Simon’s message'),
              dict(kind='hook_block',hook_event='Stop',ts=stamp,reason='another hold',component='old.py'),
              dict(kind='hook_block',hook_event='Stop',ts=old,reason='old day'),dict(kind='hook_block',hook_event='PreToolUse',ts=stamp)]
        with patch.object(sb.config_events,'query',return_value=rows), patch.object(orchestrator_log,'_append') as append:
            got=sb.daily_counts(self.clock('2026-12-31'),state,complete)
            self.assertEqual((got['day'],got['held'],got['after_change']),('2026-12-30',2,True))
            self.assertEqual(got['by_reason'],{'unanswered-human-input':1,'old.py':1})
            self.assertEqual(append.call_args.args[0][0]['held'],2)
            self.assertIsNone(sb.daily_counts(self.clock('2026-12-31'),state,complete),'one write per day')
            append.assert_called_once()

    def test_missing_empty_skipped_partial_and_failed_sources_never_emit_zero(self):
        state=self.folder/'events'
        sb.daily_counts(self.clock('2026-12-29'),state,dict(complete=True))
        with patch.object(sb.config_events,'query',return_value=[]), patch.object(orchestrator_log,'_append') as append:
            for result in (None,dict(skipped='locked'),dict(complete=False),dict(complete=True)):
                self.assertIsNone(sb.daily_counts(self.clock('2026-12-31'),state,result))
            state.mkdir()
            (state/'events-2026-12.jsonl').touch()
            self.assertIsNone(sb.daily_counts(self.clock('2026-12-31'),state,dict(complete=True)))
            append.assert_not_called()
        self.logs()
        with patch.object(sb.config_events,'query',side_effect=OSError('unreadable')), patch.object(orchestrator_log,'_append') as append:
            self.assertIsNone(sb.daily_counts(self.clock('2026-12-31'),state,dict(complete=True)))
            append.assert_not_called()

    def test_daily_count_is_written_to_an_isolated_native_log(self):
        state=self.logs()
        sb.daily_counts(self.clock('2026-12-29'),state,dict(complete=True))
        stamp=sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(self.clock('2026-12-30')))
        with patch.object(sb.config_events,'query',return_value=[dict(kind='config_script_run',ts=stamp)]), patch.object(orchestrator_log,'log_path',return_value=self.folder/'journal.jsonl'):
            got=sb.daily_counts(self.clock('2026-12-31'),state,dict(complete=True))
        row=json.loads((self.folder/'journal.jsonl').read_text())
        self.assertEqual((row['t'],row['held'],row['after_change']),('stop-daily',0,True))
        self.assertEqual(got['day'],'2026-12-30')

    def test_broken_lines_and_other_days_never_count_as_a_readable_day(self):
        state=self.logs()
        sb.daily_counts(self.clock('2026-12-29'),state,dict(complete=True))
        log=state/'events-2026-12.jsonl'
        old=sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(self.clock('2026-12-29')))
        later=sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(self.clock('2026-12-31')))
        for text in ('not json\n{broken\n',
                     json.dumps(dict(kind='config_script_run',ts=old))+'\n'+json.dumps(dict(kind='config_script_run',ts=later))+'\n'):
            with self.subTest(text=text), patch.object(orchestrator_log,'_append') as append:
                log.write_text(text)
                self.assertIsNone(sb.daily_counts(self.clock('2026-12-31'),state,dict(complete=True)))
                append.assert_not_called()
                self.assertEqual(json.loads((sb.STATE/'daily.json').read_text())['last_day'],'')

    def test_a_quiet_day_stays_unknown_and_never_stalls_the_days_after_it(self):
        state=self.logs()
        sb.daily_counts(self.clock('2026-12-28'),state,dict(complete=True))
        stamp=lambda day: sb.time.strftime('%Y-%m-%dT%H:%M:%SZ',sb.time.gmtime(self.clock(day)))
        rows=[dict(kind='config_script_run',ts=stamp(day)) for day in ('2026-12-29','2026-12-31')]
        got=[]
        with patch.object(sb.config_events,'query',return_value=rows), patch.object(orchestrator_log,'log_path',return_value=self.folder/'journal.jsonl'):
            for _ in range(4):
                row=sb.daily_counts(self.clock('2027-01-01'),state,dict(complete=True))
                got.append(row and row['day'])
        self.assertEqual(got,['2026-12-29','2026-12-31',None,None])

    def test_only_the_last_retired_rule_is_still_read(self):
        self.assertEqual([row[0] for row in sb.RULES], ['unanswered-human-input'])
        self.assertIsNone(sb.rule_of('Missing: what you need to do'))
        self.assertIsNone(sb.rule_of('Verify before answering'))
        self.assertIsNone(sb.rule_of('Connector ladder REQUIRED NEXT STEP'))
        self.assertEqual(sb.rule_of('Reply to Simon’s message before ending this turn.')[0], 'unanswered-human-input')



    def test_scoring_keeps_native_event_identity_and_ignores_retired_rules(self):
        event = dict(ts='2026-12-29T08:00:00Z', hook_event='Stop', reason='Reply to Simon’s message',
                     session_id='fixture', source_ref=dict(file='fixture.jsonl', offset=10))
        with patch.object(sb.config_events, 'query', return_value=[event, dict(event, reason='Missing: what you need to do')]), \
             patch.object(sb, 'around', return_value=('', 0, 'The requested answer.')), patch.object(sb, 'reports', return_value=[]):
            rows = sb.scored(now=1_800_000_000)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source'], event['source_ref'])
        self.assertEqual(rows[0]['session'], 'fixture')
        self.assertEqual(rows[0]['outcome'], 'true')


    def test_repair_is_queued_once(self):
        now = 1_800_000_000
        row = dict(at=now-60, rule='unanswered-human-input', owner='bin/obligations.py', outcome='false',
                   reply='fixture', session='fixture', case=dict(reason='Reply to Simon’s message', held='An answer.', next='An answer.', tools_between=0))
        with tempfile.TemporaryDirectory() as folder, patch.object(sb, 'STATE', Path(folder)), \
             patch.object(sb, 'scored', return_value=[row, dict(row, at=now-30)]), patch.object(sb, 'daily_counts'), \
             patch.object(sb, 'brief', return_value=Path(folder)/'brief.md'), patch.object(sb, 'queue', return_value=True):
            sent = []
            send = lambda rule, path: (sent.append(rule), True)[1]
            self.assertEqual(set(sb.check(now=now, changed=lambda *_: 0, open_rules=set(), send=send)), {'unanswered-human-input'})
            self.assertEqual(sb.check(now=now+1, changed=lambda *_: 0, open_rules=set(), send=send), {})
            self.assertEqual(sent, ['unanswered-human-input'])

    def test_a_broken_pass_never_holds_a_prompt(self):
        with patch.object(sys, 'stdin', io.StringIO('{}')), patch.object(sb, 'hook', side_effect=OSError('unreadable')):
            self.assertEqual(sb.main(['hook']), 0)


if __name__ == '__main__':
    unittest.main()
