#!/usr/bin/env python3
"""bin/agent_door.py on stand-in terminals: facts flow to every role, shared kinds are counted, and no text is exported."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door as door  # noqa: E402
import worker_liveness as wl  # noqa: E402


def terminal(address, parent=None, **labels):
    return address, {"address": address, "parent": parent, "labels": dict({"profile": "work"}, **labels), "status": {"app": "claude"}}


FLEET = dict([
    terminal("orc", role="orchestrator"), terminal("rev", role="reviewer"),
    terminal("other", role="orchestrator", profile="client"),
    terminal("cfg", "orc", role="sub-orchestrator", scope="config", profile="own"),
    terminal("w1", "orc", launch_id="1"), terminal("box/w2", "orc", launch_id="2"), terminal("helper", "w1", launch_id="3"),
    terminal("fix", "rev", launch_id="4"), terminal("c1", "cfg", launch_id="5", profile="own"),
    terminal("c2", "cfg", launch_id="6", scope="config", profile="own"), terminal("client-w", "other", launch_id="7", profile="client"),
    terminal("orphan", launch_id="8"), terminal("chat"),
    ("shell", {"address": "shell", "parent": None, "labels": {}, "agent": "zsh"}),
])


def get(address):
    return FLEET.get(address, {})




class Reader(unittest.TestCase):
    def test_display_lookup_on_32_mib_is_bounded_and_timeout_is_unknown(self):
        import reply_shape
        import time
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'large.jsonl'
            line = b'{"type":"assistant","message":{"content":"no prompt here"}}\n'
            path.write_bytes(line * (32 * 1024 * 1024 // len(line) + 1))
            began = time.monotonic()
            result = door.reader(payload={'transcript_path': str(path)}, budget_s=.025, delegated=False)
            elapsed = time.monotonic() - began
            self.assertLess(elapsed, .1)
            self.assertIn(result, ('person', 'unknown'))
            print(f'32 MiB display reader lookup: {elapsed * 1000:.2f} ms; {result}')
            def slow(_):
                time.sleep(.2)
                return 'later human input', True, False
            with patch.object(reply_shape, 'latest_prompt', side_effect=slow):
                began = time.monotonic()
                self.assertEqual(door.reader(payload={'transcript_path': str(path)}, budget_s=.025), 'unknown')
                self.assertLess(time.monotonic() - began, .1)

    def test_agent_parent_bot_job_and_file_have_no_style_checks(self):
        import outbound_message
        import reply_shape
        text = ('REPORT without a label! 😊\n' + 'very long prose ' * 2000)
        for tool, given in (('hc', {}), ('SendMessage', {'to': 'cfg'}), ('Agent', {}), ('Write', {}), ('Edit', {})):
            audience = door.reader(tool=tool, given=given, get=get)
            self.assertEqual(audience, 'agent')
            self.assertEqual(outbound_message.problems(text, audience), [])
            self.assertEqual(reply_shape.problems(text, audience=audience), {})
        self.assertEqual(door.reader(delegated=True, first=True, human=True), 'agent')
        self.assertEqual(door.reader(delegated=True, headless=True), 'agent')
        self.assertEqual(door.reader(delegated=True, first=False, human=True), 'person')

    def test_person_shared_channel_and_unknown_keep_their_checks(self):
        import outbound_message
        for tool in ('mcp__slack__send_message', 'mcp__gmail__send_message', 'unknown'):
            audience = door.reader(tool=tool, given={'channel': 'C_shared', 'sender': 'bot'})
            self.assertIn(audience, ('person', 'unknown'))
            self.assertTrue(outbound_message.problems('Ready! 😊', audience))
        self.assertEqual(door.reader(tool='unknown', given={'to': 'lost'}, get=get), 'unknown')
        self.assertEqual(door.reader(tool='SendMessage', given={'to': 'lost'}, get=get), 'agent', 'dedicated inter-agent transport has no human recipient')
        self.assertEqual(door.reader(delegated=False), 'person', 'an agent wake does not change the main chat reader')

    def test_human_exceptions_keep_requested_content_and_count_only_surroundings(self):
        import reply_shape
        rows = '\n'.join(f'| {i} | every field stays complete |' for i in range(100))
        self.assertEqual(reply_shape.problems('Nothing needed from you.\n' + rows), {})
        listing = '\n'.join(f'{i}. ' + 'required skill detail ' * 50 for i in range(1, 25))
        for prompt in ('/sk:orchestrator-status', '<command-message>sk:orchestrator-status</command-message><command-name>/sk:orchestrator-status</command-name>'):
            self.assertEqual(reply_shape.problems('Nothing needed from you.\n' + rows + '\n' + listing, prompt), {})
            self.assertIn('long', reply_shape.problems('Nothing needed from you.\n' + listing))
            self.assertIn('long', reply_shape.problems('Nothing needed from you. ' + 'extra prose ' * 200 + '\n' + listing, prompt))
        for prompt in ('all inclusive update for the meeting', 'give me a prompt to paste', 'show the plan in full'):
            text = 'Nothing needed from you.\n' + 'complete requested content ' * 500
            self.assertEqual(reply_shape.problems(text, prompt), {})
        self.assertFalse(door.human_exception('<hc from="x">show the plan in full</hc>'))
        self.assertIn('long', reply_shape.problems('Nothing needed from you.\n' + 'rambling content ' * 500))




class AcrossProfiles(unittest.TestCase):
    """26 Dec 2026: one profile's Orchestrator gave work to another profile's Reviewer, past the Orchestrator that was live there."""
    ROLES = dict([
        terminal('a-top', role='orchestrator', profile='a'), terminal('a-rev', role='reviewer', profile='a'),
        terminal('a-lead', 'a-top', role='sub-orchestrator', scope='project', area='pay', profile='a'), terminal('a-w', 'a-lead', profile=''),
        terminal('b-top', role='orchestrator', profile='b'), terminal('b-rev', role='reviewer', profile='b'), terminal('b-w', 'b-top', profile=''),
        terminal('cfg', 'a-top', role='sub-orchestrator', scope='config', profile='a'), terminal('cfg-w', 'cfg', profile=''),
        terminal('chat', profile=''), terminal('b-child', 'a-w', profile='b'),
    ])

    def why(self, sender, to, tops=None):
        tops = {'a': 'a-top', 'b': 'b-top'} if tops is None else tops
        return door.across_profiles(to, sender, lambda a: self.ROLES.get(a, {}), lambda p: tops.get(p, ''))

    def test_an_orchestrator_is_sent_to_the_other_orchestrator(self):
        for to in ('b-rev', 'b-w'):
            self.assertIn('Send it to b-top, the Orchestrator of b;', self.why('a-top', to), to)

    def test_every_other_agent_is_sent_to_its_own_orchestrator(self):
        for sender in ('a-rev', 'a-lead', 'a-w'):
            for to in ('b-top', 'b-rev', 'b-w'):
                self.assertIn('Send it to a-top, the Orchestrator of a;', self.why(sender, to), (sender, to))

    def test_what_goes_on_as_before(self):
        for sender, to in (('a-top', 'b-top'), ('b-top', 'a-top'), ('a-top', 'a-rev'), ('a-w', 'a-lead'), ('a-rev', 'a-top'),
                           ('b-rev', 'cfg'), ('b-w', 'cfg'), ('cfg', 'b-top'), ('b-top', 'cfg-w'), ('a-w', 'b-child'), ('b-child', 'a-w'),
                           ('chat', 'b-rev'), ('a-top', 'chat'), ('a-top', 'nobody'), ('nobody', 'b-rev')):
            self.assertEqual(self.why(sender, to), '', (sender, to))

    def test_the_config_area_also_goes_through_the_orchestrator(self):
        self.assertIn('Send it to b-top', self.why('cfg', 'b-rev'))

    def test_without_a_live_orchestrator_it_says_how_to_start_one(self):
        self.assertIn('agent_roles.py start orchestrator', self.why('a-top', 'b-rev', {}))

    def test_an_unreadable_terminal_refuses_nothing(self):
        def broken(_):
            raise ValueError('no answer')
        self.assertEqual(door.across_profiles('b-rev', 'a-top', broken, lambda p: ''), '')


class Door(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        env=patch.dict(os.environ,AGENT_DOOR_STATE=tmp.name+'/door',AGENT_ORCHESTRATOR_LOG=tmp.name+'/events.jsonl');env.start();self.addCleanup(env.stop)

    def test_every_role_pair_passes_even_when_obsolete_refuse_mode_is_requested(self):
        for mode in ('count','refuse'):
            with patch.object(door,'table',return_value=dict(door.table(),mode=mode)):
                for sender in FLEET:
                    for target in FLEET:self.assertEqual(door.check(target,'a made-up fact',sender,get),'',(sender,target,mode))

    def test_shared_kind_definition_is_used_by_classifier_and_message_check(self):
        self.assertIsNotNone(getattr(door,'message_kind',None),'shared message classifier missing')
        rules=door.table();rules['kinds']['progress']['labels']=['TICK']
        with patch.object(door,'table',return_value=rules):
            self.assertEqual(door.message_kind('TICK: fixture update'),'progress')
            door.check('orc','TICK: fixture update','w1',get)
        self.assertEqual(door.rows(1)[0].get('kind'),'progress')
        for text,want in [('REPORT: done','done'),('BLOCKED: a dependency','blocked'),
                          ('QUESTION FOR SIMON: a choice','question'),('RISK: loss','risk'),('CONFLICT: two areas','conflict'),
                          ('PROGRESS: building\nRISK: loss','risk'),('[from worker] PROGRESS: building','progress'),
                          ('> PROGRESS: quoted','unknown'),('```\nPROGRESS: quoted\n```','unknown'),('plain prose','unknown')]:
            self.assertEqual(door.message_kind(text),want,text)

    def test_messages_are_counted_against_the_rows_that_ended(self):
        import obligations
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'.context').mkdir()
            for n in (1,2):
                obligations.store_add(root,{'t':'open','id':f'r{n}','item':'work','owner':'t1','next':'go on'})
            obligations.store_add(root,{'t':'close','id':'r1','evidence':'commit abc1234'})
            obligations.store_add(root,{'t':'close','id':'r1','evidence':'commit abc1234'})
            with patch.object(door,'rows',return_value=[{'verdict':'counted'},{'verdict':'refused'},{'verdict':''}]), \
                    patch.object(obligations,'store_roots',return_value=[root]):
                self.assertEqual(door.per_finished(),(2,1))
            with patch.object(door,'rows',return_value=None),patch.object(obligations,'store_roots',return_value=[root/'gone']):
                self.assertEqual(door.per_finished(),(None,None))

    def test_new_records_contain_no_text_and_count_worker_sends_to_top(self):
        text='PROGRESS: private fixture text'
        door.check('orc',text,'w1',get)
        row,=door.rows(1)
        self.assertNotIn(text,json.dumps(row));self.assertNotIn('text',row)
        self.assertEqual((row.get('kind'),row.get('verdict')),('progress','counted'))
        self.assertTrue(row.get('hashes'))
        self.assertEqual((door.state_dir()/'messages.jsonl').stat().st_mode & 0o777,0o600)
        for verdict in ('refused','note'):door.append(dict(row,verdict=verdict))  # never sent, or a remark on a counted send
        data=door.report(1)
        self.assertIsInstance(data,list,'the report exports aggregates, not raw rows or text')
        self.assertEqual(data,[dict(kind='progress',count=1,worker_to_top=1,sub_to_top=0,unknown_identity=0)])

    def test_unknown_identity_or_a_failed_counter_write_never_refuses(self):
        self.assertEqual(door.check('gone','plain fact','orphan',get),'')
        row,=door.rows(1)
        self.assertEqual(row.get('kind'),'unknown');self.assertFalse(row.get('identity_known'))
        with patch.object(door,'state_dir',side_effect=OSError('fixture unwritable')):
            self.assertEqual(door.check('orc','RISK: fixture','w1',get),'')

    def test_unreadable_or_missing_counter_source_is_unknown_not_zero_observed_sends(self):
        self.assertIsNotNone(getattr(door,'counts',None),'aggregate-only exporter missing')
        self.assertIn('unobserved-source',[r['kind'] for r in door.report(1)])
        folder=door.state_dir();folder.mkdir(parents=True)
        (folder/'messages.jsonl').write_text('malformed fixture\n')
        self.assertIn('unobserved-source',[r['kind'] for r in door.report(1)])

    def test_raw_send_hook_counts_without_a_message_permission_refusal(self):
        payload=dict(hook_event_name='PreToolUse',session_id='s',tool_input=dict(command="hc send fix '[from orc] PROGRESS: fixture'"))
        for mode in ('count','refuse'):
            with patch.dict(os.environ,HC_TERMINAL_ID='orc',WORKER_LIVENESS_STATE=os.environ['AGENT_DOOR_STATE']), \
                 patch.object(door,'table',return_value=dict(door.table(),mode=mode)),patch('agent_sends.note'), \
                 patch.object(wl,'hc_json',side_effect=lambda args,**kw:get(args[1])),patch('builtins.print') as out, \
                 patch.object(sys,'stdin',new=__import__('io').StringIO(json.dumps(payload))):
                wl.main(['delivery-hook'])
            self.assertNotIn('deny',str(out.call_args_list),mode)

    def test_managed_dispatch_counts_once_and_pending_observation_is_not_a_new_send(self):
        import contextlib,agent_roles,machine_allocator
        text='[from w1] PROGRESS: fixture'
        with patch.dict(os.environ,HC_TERMINAL_ID='w1',WORKER_LIVENESS_STATE=str(door.state_dir()/'dispatch')), \
             patch.object(wl,'untagged_sender',return_value=[]),patch.object(wl,'hc_json',side_effect=lambda args,**kw:get(args[1])), \
             patch.object(machine_allocator,'machine_alias',return_value=None),patch.object(machine_allocator,'read_registry',return_value={}), \
             patch.object(machine_allocator,'start_order_guard',side_effect=lambda *a,**k:contextlib.nullcontext(True)), \
             patch.object(wl,'confirm_send',side_effect=[dict(delivered=False,pending=True,before=1),dict(delivered=True),dict(delivered=True)]):
            self.assertTrue(wl.dispatch('orc',text).get('pending'))
            self.assertEqual(len(door.rows(1) or []),1,'managed sends bypassed the counter')
            self.assertTrue(wl.dispatch('orc',text)['delivered'])
            self.assertEqual(len(door.rows(1)),1,'pending observations are not new sends')
            with patch.object(agent_roles,'profile_here',return_value=('work',False)),patch.object(agent_roles,'find',return_value=dict(address='orc',status='idle')):
                self.assertEqual(agent_roles.send(agent_roles.load(),'orchestrator','/fixture',text),(0,'orc'))
            self.assertEqual(len(door.rows(1)),2,'role helper and central dispatch must not count twice')
            with patch.object(door,'check',side_effect=RuntimeError('fixture counter failed')),patch.object(wl,'confirm_send',return_value=dict(delivered=True)):
                self.assertTrue(wl.dispatch('orc',text)['delivered'],'counter failure must not lose a delivered message')

    def test_a_message_the_receiver_took_in_mid_work_is_delivered_though_its_turn_number_stands_still(self):
        import contextlib,machine_allocator,merge_record,tempfile,time
        text='[from w1] SUMMARY: fixture\n- one row'
        with tempfile.TemporaryDirectory() as tmp:
            chat=Path(tmp)/'a-project'/'s1.jsonl';chat.parent.mkdir()
            stamp=lambda ago:time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time()-ago))
            def write(*rows):chat.write_text(''.join(json.dumps(r,separators=(',',':'))+'\n' for r in rows))
            took=lambda words,ago=0:dict(type='attachment',timestamp=stamp(ago),attachment=dict(type='queued_command',prompt=words))
            with patch.dict(os.environ,HC_TERMINAL_ID='w1',WORKER_LIVENESS_STATE=tmp+'/state',WORKER_LIVENESS_PROJECTS=tmp), \
                 patch.object(wl,'untagged_sender',return_value=[]),patch.object(wl,'hc_json',side_effect=lambda args,**kw:get(args[1])), \
                 patch.object(merge_record,'terminal_session',return_value='s1') as session, \
                 patch.object(machine_allocator,'machine_alias',return_value=None),patch.object(machine_allocator,'read_registry',return_value={}), \
                 patch.object(machine_allocator,'start_order_guard',side_effect=lambda *a,**k:contextlib.nullcontext(True)), \
                 patch.object(wl,'confirm_send',return_value=dict(delivered=False,pending=True,before=1,receipt=dict(turn=1))):
                write()
                self.assertTrue(wl.dispatch('orc',text).get('pending'))
                for why,rows in (('nothing taken',()),
                                 ('it waits in the queue',(dict(type='queue-operation',operation='enqueue',timestamp=stamp(0),content=text),)),
                                 ('the same text of an hour ago',(took(text,3600),)),
                                 ('another text',(took('[from w1] SUMMARY: fixture'),)),
                                 ('a longer one that quotes it',(took(text+'\n- a second row'),took('<hc from="w2">see: '+text+'</hc>'))),
                                 ('a command that printed it',(dict(type='user',timestamp=stamp(0),toolUseResult=dict(stdout=text),message=dict(content=text)),))):
                    write(*rows)
                    self.assertFalse(wl.dispatch('orc',text)['delivered'],why)
                write(took('<pasted_content id="1">\n<hc from="w1">'+text+'</hc>\n</pasted_content id="1">'))
                self.assertFalse(wl.taken('box/orc',text,0),'another machine gives no answer')
                with patch.object(wl,'confirm_send',return_value=dict(delivered=False,verdict='WEDGED',next='look')):
                    self.assertFalse(wl.dispatch('orc',text)['delivered'],'a stuck chat stays a stuck chat')
                self.assertTrue(wl.dispatch('orc',text).get('pending'))
                self.assertTrue(wl.dispatch('orc',text)['delivered'],'it was read, and counted as lost')
                self.assertTrue(session.called)
                self.assertTrue(wl.dispatch('orc',text).get('pending'),'a later send of the same words is a new one')

    def test_fleet_exports_aggregate_counts_only_and_marks_unavailable_peers(self):
        self.assertIsNotNone(getattr(door,'counts',None),'aggregate-only exporter missing')
        aggregate=dict(kind='done',count=3,worker_to_top=2,sub_to_top=1,unknown_identity=0)
        result=type('Result',(),dict(returncode=0,stdout=json.dumps([aggregate])))()
        with patch('agent_sends._remotes',return_value=['box','gone']),patch.object(door.subprocess,'run',side_effect=[result,OSError('unavailable')]) as run:
            data=door.report(1,fleet=True)
        self.assertIsInstance(data,list,'fleet output must be aggregates')
        self.assertIn(aggregate,data)
        self.assertIn(dict(kind='unavailable-machines',count=1,worker_to_top=0,sub_to_top=0,unknown_identity=0),data)
        self.assertTrue(all('--counts-only' in call.args[0][-1] for call in run.call_args_list),'no raw-row fallback to an old peer')
        raw=type('Result',(),dict(returncode=0,stdout=json.dumps([dict(text='PRIVATE FIXTURE',at=1)])))()
        with patch('agent_sends._remotes',return_value=['box']),patch.object(door.subprocess,'run',return_value=raw):
            data=door.report(1,fleet=True)
        self.assertNotIn('PRIVATE FIXTURE',json.dumps(data));self.assertEqual(data[0]['kind'],'unavailable-machines')

    def test_cli_json_never_exports_historical_text(self):
        import contextlib,io
        folder=door.state_dir();folder.mkdir(parents=True)
        (folder/'messages.jsonl').write_text(json.dumps(dict(at=__import__('time').time(),text='HISTORICAL PRIVATE FIXTURE',sender='worker',recipient='orchestrator'))+'\n')
        out=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
            try:code=door.main(['report','--counts-only','--json'])
            except SystemExit as error:self.fail('counts-only capability missing: '+str(error.code))
        self.assertEqual(code,0);self.assertNotIn('HISTORICAL PRIVATE FIXTURE',out.getvalue())
        self.assertEqual(json.loads(out.getvalue())[0]['kind'],'unknown')


if __name__=='__main__':unittest.main()
