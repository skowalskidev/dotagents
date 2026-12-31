#!/usr/bin/env python3
"""Periodic health scheduling, incident ownership and cleanup boundaries, entirely offline."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(CONFIG_EVENTS_HOME=_own + '/config_events_home')
atexit.register(shutil.rmtree, _own, True)
import machine_health as h


class Health(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, AGENT_MACHINE_HEALTH_STATE=self.tmp.name, AGENT_MACHINE_HEALTH='on',
                              AGENT_ORCHESTRATOR_LOG=str(Path(self.tmp.name) / 'log.jsonl'),
                              AGENT_MACHINE_REGISTRY=str(Path(self.tmp.name) / 'machines.json'))
        self.env.start()
        self.addCleanup(self.env.stop)
        import tab_resume
        for name, value in (('shut', ({}, [])), ('asked', {})):  # never this machine's own keys
            one = patch.object(tab_resume, name, return_value=value)
            setattr(self, name, one.start())
            self.addCleanup(one.stop)

    def test_a_machine_whose_key_only_he_can_open_is_a_finding_with_its_command(self):
        import obligations
        why = 'his keychain holds no passphrase for its key /k. Once: `ssh-add /k`'
        def ran():
            with patch.object(h.status, 'fleet', return_value={'bed': {'left_alone': True, 'unknown': 'quiet on his order, not measured'}}), \
                    patch.object(h, 'admission_findings', return_value=[]), patch.object(h.status, 'save'), patch.object(obligations, 'store_state', return_value=({}, [])), \
                    patch.object(obligations, 'store_add') as add:
                return [(f['machine'], f['kind']) for f in h.run_check(self.tmp.name, 't2')['findings']], add
        self.shut.return_value = ({}, ['bed'])
        self.assertEqual(ran()[0], [], 'nobody could look: that is no finding')
        self.shut.return_value = ({'bed': why}, [])
        found, add = ran()
        self.assertEqual(found, [('bed', 'locked-key')])
        self.assertIn('bed locked-key', add.call_args.args[1]['item'])
        self.assertIn('bed: ' + why, add.call_args.args[1]['next'])
        self.shut.return_value, self.asked.return_value = ({}, ['bed']), {'bed': why}
        self.assertEqual(ran()[0], [('bed', 'locked-key')], 'and no end of one')

    def test_thresholds_preserve_unknowns_and_do_not_treat_cpu_as_failure(self):
        row = {'cpu_percent': 100, 'herdr_available': True, 'logs': {}, 'auth': {},
               'memory': {'ram_gib': 16, 'mem_available_gib': 8}}
        self.assertEqual(h.findings({'box': row}), [])
        row.update(swap_percent=99)
        self.assertEqual(h.findings({'box': row}), [])
        row['memory']['mem_available_gib'] = 0.5
        row.update(stale_candidates=2)
        row['memory']['memory_pressure_level'] = 2
        row['logs'] = {'new_oom_events': 1, 'unknown': ['denied'], 'failed_units': {'system': ['x.service']}}
        kinds = {x['kind'] for x in h.findings({'box': row})}
        self.assertTrue({'swap-headroom', 'memory-pressure', 'oom', 'unknown-logs', 'failed-units', 'idle-candidates'} <= kinds)
        self.assertEqual(h.findings({'box': {'unknown': 'offline'}})[0]['kind'], 'unknown')

    def review_row(self):
        return {'at': 100000, 'herdr_available': True, 'processes_available': True,
                'stale_candidates': 1, 'zombies': 1,
                'terminals': [{'address': 't2', 'pid': 42, 'agent': 'codex', 'status': 'done',
                               'status_ms': 1000, 'birth': 'boot:2', 'stale_candidate': True, 'idle_s': 9000}],
                'zombie_processes': [{'pid': 51, 'ppid': 42, 'name': 'codex',
                                      'birth': 'boot:1', 'parent_birth': 'boot:2', 'parent_live': True}]}

    def test_reviewed_repeat_does_not_reopen_but_raw_finding_stays(self):
        row = self.review_row()
        proof = Path(self.tmp.name) / 'report.md'
        proof.write_text('live parent retained; no cleanup authorized')
        h.status.atomic_json(Path(self.tmp.name) / 'latest.json', {'box': row})
        with patch.object(h.time, 'time', return_value=100001):
            record = h.acknowledge('box', 'idle-candidates', str(proof), 'reviewed retention', 'retained')
        self.assertNotIn('zombies', {x['kind'] for x in h.findings({'box': row})}, 'its parent may still collect it')
        self.assertNotIn('zombies', {x['kind'] for x in h.findings({'box': row}, {'box': {**row, 'zombie_processes': [{**row['zombie_processes'][0], 'birth': 'other'}]}})})
        issues = h.findings({'box': row}, {'box': row})
        records = {'box/idle-candidates': record}
        pending, muted = h.reviewed_findings({'box': row}, issues, records, 100002)
        self.assertEqual([x['kind'] for x in pending], ['zombies'])
        self.assertEqual(muted[0]['review']['verdict'], 'retained')
        # Increasing idle age alone does not create a new owner.
        row['terminals'][0]['idle_s'] += 8000
        self.assertEqual(len(h.reviewed_findings({'box': row}, issues, records, 100003)[1]), 1)
        row.update(zombies=0, zombie_processes=[])
        with patch.object(h.status, 'fleet', return_value={'box': row}), patch.object(h.status, 'save'), \
                patch.object(h.time, 'time', return_value=100004), patch.object(h, 'obligation', return_value=None) as obligation:
            report = h.run_check(self.tmp.name)
        self.assertEqual(report['findings'], [])
        self.assertEqual(len(report['observed_findings']), 1)
        self.assertEqual(len(report['suppressed_findings']), 1)
        self.assertEqual(obligation.call_args.args[-1], [])

    def test_each_pass_writes_the_hours_since_the_one_before(self):
        # No pass ran for seven hours on 25 Dec 2026 and no number said so.
        for at in (100000, 100000 + 7.25 * 3600):
            with patch.object(h.status, 'fleet', return_value={}), patch.object(h.status, 'save'), \
                    patch.object(h, 'admission_findings', return_value=[]), patch.object(h, 'obligation', return_value=None), \
                    patch.object(h.time, 'time', return_value=at):
                h.run_check(self.tmp.name)
        rows = [json.loads(line) for line in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
        self.assertEqual([r['gap_h'] for r in rows if r['t'] == 'health-pass'], [None, 7.25])

    def test_expired_changed_and_unmeasured_identities_alert_again(self):
        row = self.review_row()
        for kind in h.REVIEW_KINDS:
            issues = [{'machine': 'box', 'kind': kind}]
            record = dict(key=h.evidence_key(row, kind), at=100, expires_at=200,
                          evidence='private/report.md', reason='reviewed', verdict='benign')
            records = {'box/' + kind: record}
            self.assertEqual(len(h.reviewed_findings({'box': row}, issues, records, 150)[1]), 1)
            self.assertEqual(h.reviewed_findings({'box': row}, issues, records, 200)[0], issues)
            altered = json.loads(json.dumps(row))
            if kind == 'idle-candidates':
                altered['terminals'][0]['pid'] += 1
            else:
                altered['zombie_processes'][0]['birth'] = 'boot:3'
            self.assertEqual(h.reviewed_findings({'box': altered}, issues, records, 150)[0], issues)
            altered = dict(row, unknown='denied')
            self.assertEqual(h.reviewed_findings({'box': altered}, issues, records, 150)[0], issues)
        row['zombie_processes'][0]['parent_live'] = False
        self.assertIsNone(h.evidence_key(row, 'zombies'))
        row['terminals'][0].pop('status_ms')
        self.assertIsNone(h.evidence_key(row, 'idle-candidates'))

    def test_a_mac_error_count_that_takes_too_long_is_no_finding_and_every_other_gap_is(self):
        # 31 Dec 2026: both Macs raised this row on every pass, for a count that nothing acts on.
        row = {'herdr_available': True, 'logs': {'jetsam_reports': 0, 'unknown': ['unified-log-timeout']}, 'auth': {}, 'memory': {}}
        self.assertEqual(h.findings({'mac': row}), [])
        row['logs']['unknown'] += ['diagnostic-reports']
        self.assertEqual([(x['kind'], x['evidence']) for x in h.findings({'mac': row})], [('unknown-logs', 'diagnostic-reports')])

    def test_the_error_lines_of_a_mac_are_no_fault_and_those_of_a_server_are(self):
        """27 Dec 2026: the hourly check stood red for the 44,681 error lines a Mac writes by itself."""
        kinds = lambda logs: [f['kind'] for f in h.findings({'box': dict(self.review_row(), logs=logs)}) if f['kind'] in ('journal-errors', 'jetsam')]  # noqa: E731
        self.assertEqual(kinds({'journal_errors': 44681, 'jetsam_reports': 0}), [])
        self.assertEqual(kinds({'journal_errors': 44681, 'jetsam_reports': 2}), ['jetsam'])
        self.assertEqual(kinds({'journal_errors': 3}), ['journal-errors'])

    def test_review_never_silences_incidents_and_requires_fresh_evidence(self):
        row = self.review_row()
        proof = Path(self.tmp.name) / 'report.md'
        proof.write_text('reviewed')
        h.status.atomic_json(Path(self.tmp.name) / 'latest.json', {'box': row})
        with patch.object(h.time, 'time', return_value=100001):
            for kind in ('oom', 'journal-errors', 'unknown', 'failed-units'):
                with self.assertRaises(ValueError):
                    h.acknowledge('box', kind, str(proof), 'reviewed')
                issue = {'machine': 'box', 'kind': kind}
                self.assertEqual(h.reviewed_findings({'box': row}, [issue], {'box/' + kind: {}}, 150)[0], [issue])
            for hours in (0, 25, float('nan')):
                with self.assertRaises(ValueError):
                    h.acknowledge('box', 'idle-candidates', str(proof), 'reviewed', hours=hours)
            with self.assertRaises(ValueError):
                h.acknowledge('box', 'idle-candidates', str(proof) + '.missing', 'reviewed')
        with patch.object(h.time, 'time', return_value=101000), self.assertRaises(ValueError):
            h.acknowledge('box', 'idle-candidates', str(proof), 'reviewed')

    def test_due_is_global_and_nonblocking_and_retries_after_cadence(self):
        class Child:
            pid = 987654
        with patch.object(h.subprocess, 'Popen', return_value=Child()) as launch, patch.object(h.time, 'time', return_value=100000):
            a = h.start_due(self.tmp.name, 't2')
            b = h.start_due(self.tmp.name, 't3')
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(a['pid'], 987654)
        self.assertEqual(b['skipped'], 'not due')
        self.assertTrue(launch.call_args.kwargs['start_new_session'])
        with patch.object(h.subprocess, 'Popen', return_value=Child()) as launch, patch.object(h.time, 'time', return_value=108000):
            h.start_due(self.tmp.name, 't2')
        self.assertEqual(launch.call_count, 1)

    def test_a_read_only_pass_never_takes_the_cleanup_turn(self):
        # 25 Dec 2026: the five-minute watch would have won the shared two hours nearly every time, and no cleanup would have run.
        def due(at, **kw):
            with patch.object(h.subprocess, 'Popen') as launch, patch.object(h.time, 'time', return_value=at):
                launch.return_value.pid = 987654
                h.start_due(self.tmp.name, 't2', **kw)
            return [('--cleanup' in c.args[0]) for c in launch.call_args_list]
        self.assertEqual(due(100000), [False])
        self.assertEqual(due(100001, cleanup=True), [], 'never beside a running pass')
        later = 100001 + h.RUN_BUDGET_S
        self.assertEqual(due(later, cleanup=True), [True])
        self.assertEqual(due(later + h.CADENCE_S), [False])
        self.assertEqual(due(later + h.CADENCE_S + h.RUN_BUDGET_S, cleanup=True), [True], 'the read-only pass keeps the time of the last cleanup')
        self.assertEqual(due(later + h.CADENCE_S + 2 * h.RUN_BUDGET_S, cleanup=True), [], 'once in two hours')
        self.assertEqual(due(later + h.CADENCE_S + 3 * h.RUN_BUDGET_S, force=True), [False])
        self.assertEqual(due(later + h.CADENCE_S + 4 * h.RUN_BUDGET_S, cleanup=True), [], 'a forced read-only pass does not forget the last cleanup')

    def test_forced_nightly_and_disabled_fixture(self):
        with patch.dict(os.environ, AGENT_MACHINE_HEALTH='off'), patch.object(h.subprocess, 'Popen') as launch:
            self.assertEqual(h.start_due(self.tmp.name)['skipped'], 'disabled')
        launch.assert_not_called()
        h.status.atomic_json(Path(self.tmp.name) / 'schedule.json', {'at': 100000})
        with patch.object(h.time, 'time', return_value=100001), patch.object(h.subprocess, 'Popen') as launch:
            launch.return_value.pid = 987654
            h.start_due(self.tmp.name, force=True)
        launch.assert_called_once()

    def test_cleanup_only_delegates_to_reaper_and_skips_unknown(self):
        with patch.object(h.status, 'run', return_value=(0, '')) as run:
            results = h.cleanup_machines({'local': {}, 'box': {}, 'offline': {'unknown': 'offline'}})
        self.assertEqual(run.call_count, 2)
        self.assertIn('session-reaper.py', ' '.join(run.call_args_list[0].args[0]))
        self.assertIn('session-reaper.py', ' '.join(run.call_args_list[1].args[0]))
        self.assertEqual(results['offline'], 'skipped: machine not measured')
        self.assertFalse(any('kill' == arg for call in run.call_args_list for arg in call.args[0]))

    def test_no_background_pass_contacts_a_machine_he_ordered_quiet(self):
        """25 Dec 2026: the health pass read a machine half an hour after "nothing may run there until I'm awake"."""
        import machine_allocator
        import obligations
        import quota_resume
        machines = [{'name': 'bed', 'herdr': 'bed', 'state': 'ready'}, {'name': 'gone', 'herdr': 'gone', 'runs': ['none']},
                    {'name': 'desk', 'herdr': 'desk', 'state': 'ready'}]
        Path(self.tmp.name, 'machines.json').write_text(json.dumps({'machines': machines}))
        order = Path(self.tmp.name, 'sleep-order.json')
        listed = json.dumps({'machines': [{'name': m['name'], 'state': 'connected'} for m in machines]})
        reached = []
        def ran(argv, *a, **kw):
            argv = list(argv)
            if '--on' in argv:
                reached.append(argv[argv.index('--on') + 1])
            out = listed if argv[1:3] == ['machine', 'ls'] else '[]' if 'index' in argv else '{}'
            return subprocess.CompletedProcess(argv, 0, out, '')
        def everything():
            reached.clear()
            with patch('subprocess.run', side_effect=ran), patch.object(h.status, 'run', side_effect=lambda argv, *a, **kw: (0, ran(argv).stdout)), \
                 patch.object(h.status, 'snapshot', return_value={}), patch.object(quota_resume, 'no_scheduler', return_value=False), \
                 patch.object(quota_resume.shutil, 'which', return_value='/bin/hc'), patch.object(quota_resume, 'hc', side_effect=lambda *w, **kw: ran(['hc', *w])):
                rows = h.status.fleet()
                h.cleanup_machines({n: {} for n in ('bed', 'gone', 'desk')})
                quota_resume.fanout(False)
                with patch.object(obligations, 'registered', return_value=[]):
                    obligations.index(['bed', 'gone', 'desk'])
            return rows
        order.write_text(json.dumps({'quiet': True, 'until': None, 'machine': 'bed', 'ordered_at': 1}))
        rows = everything()
        self.assertEqual(set(reached), {'desk'})
        self.assertEqual(reached.count('desk'), 4, reached)  # status, cleanup, quota restart, index
        self.assertIn('quiet on his order', rows['bed']['unknown'])
        self.assertEqual([f['machine'] for f in h.findings({n: rows[n] for n in ('bed', 'gone')})], [], 'his own order raised an alert')
        order.write_text(json.dumps({'quiet': False, 'machine': 'bed', 'ordered_at': 2}))  # he is awake
        everything()
        self.assertEqual(set(reached), {'bed', 'desk'})

    def test_setup_machine_beside_queued_work_is_a_loud_finding_with_the_resume_line(self):
        now = 1797850000.0
        machines = [{'name': 'box', 'state': 'setup', 'setup_reason': 'docker cap', 'setup_since': now - 3 * 3600},
                    {'name': 'fresh', 'state': 'setup', 'setup_since': now - 600},
                    {'name': 'legacy', 'state': 'setup'},
                    {'name': 'ok', 'state': 'ready'}]
        Path(self.tmp.name, 'machines.json').write_text(json.dumps({'machines': machines}))
        Path(self.tmp.name, 'parked.json').write_text(json.dumps([{'label': 'a', 'state': 'queued'}]))
        found = {f['machine']: f for f in h.admission_findings(now)}
        self.assertEqual(sorted(found), ['box', 'legacy'])
        self.assertIn('SETUP HOLDS IDLE MACHINE: box in setup 3.0 h (docker cap) beside 1 queued', found['box']['evidence'])
        self.assertIn('--on box --setup', found['box']['evidence'])
        self.assertIn('set-state --name legacy --state ready', found['legacy']['evidence'])
        Path(self.tmp.name, 'parked.json').write_text(json.dumps([{'label': 'a', 'state': 'done'}]))
        self.assertEqual(h.admission_findings(now), [])
        import obligations
        with patch.object(obligations, 'store_state', return_value=({}, {})), patch.object(obligations, 'store_add') as add:
            h.obligation(self.tmp.name, 't2', [{'machine': 'box', 'kind': 'setup-stalled', 'evidence': 'SETUP HOLDS X'}])
        self.assertTrue(add.call_args.args[1]['next'].startswith('SETUP HOLDS X'))

    def test_read_only_pass_never_calls_cleanup(self):
        with patch.object(h.status, 'fleet', return_value={'box': {'unknown': 'offline'}}), \
                patch.object(h.status, 'save'), patch.object(h, 'obligation', return_value='machine-health'), \
                patch.object(h, 'cleanup_machines') as cleanup:
            report = h.run_check(self.tmp.name, 't2')
        cleanup.assert_not_called()
        self.assertEqual(report['obligation'], 'machine-health')

    def test_cleanup_records_observed_memory_delta_not_claimed_causality(self):
        before = {'box': {'unknown': 'test', 'memory': {'mem_available_gib': 1}, 'swap_used_gib': 8, 'agent_processes': 10}}
        after = {'box': {'unknown': 'test', 'memory': {'mem_available_gib': 3}, 'swap_used_gib': 6, 'agent_processes': 5}}
        with patch.object(h.status, 'fleet', side_effect=[before, after]), patch.object(h.status, 'save'), \
                patch.object(h, 'obligation'), patch.object(h, 'cleanup_machines', return_value={'box': 'test'}):
            h.obligation.return_value = 'machine-health'
            report = h.run_check(self.tmp.name, 't2', cleanup=True)
        self.assertEqual(report['memory_change']['box']['available_change_gib'], 2)
        self.assertEqual(report['memory_change']['box']['swap_used_change_gib'], -2)
        self.assertIn('not isolated', report['memory_change']['box']['note'])

    def test_obligation_is_single_and_quiet_window_does_not_erase_incident(self):
        import obligations
        issues = [{'machine': 'box', 'kind': 'oom'}]
        with patch.object(obligations, 'store_state', return_value=({}, {})), patch.object(obligations, 'store_add') as add:
            h.obligation(self.tmp.name, 't2', issues)
        self.assertEqual(add.call_args.args[1]['id'], 'machine-health')
        previous = dict(add.call_args.args[1], state='open')
        with patch.object(obligations, 'store_state', return_value=({'machine-health': previous}, {})), \
                patch.object(obligations, 'store_add') as add:
            h.obligation(self.tmp.name, 't2', issues)
            self.assertEqual(h.obligation(self.tmp.name, 't2', []), 'machine-health')
        add.assert_not_called()
        for state, kept in (('open', 't9'), ('withdrawn', 't2')):  # a new finding never takes an open row from who took it
            with patch.object(obligations, 'store_state', return_value=({'machine-health': dict(previous, owner='t9', state=state)}, {})), \
                    patch.object(obligations, 'store_add') as add:
                h.obligation(self.tmp.name, 't2', [*issues, {'machine': 'box', 'kind': 'zombies'}])
            self.assertEqual(add.call_args.args[1]['owner'], kept)
        with patch.object(obligations, 'store_state', return_value=({'machine-health': dict(previous, state='withdrawn')}, {})), \
                patch.object(obligations, 'store_add') as add:
            self.assertIsNone(h.obligation(self.tmp.name, 't2', []))
            h.obligation(self.tmp.name, 't2', issues)
        self.assertEqual(add.call_count, 1, 'a withdrawn incident that comes back is a new one')

    def test_heartbeat_fires_only_for_driving_session(self):
        import obligations as ob
        with patch.object(ob, 'live_terminals', return_value=[]), patch.object(ob, '_drives', return_value=False), \
                patch.object(h, 'start_due') as due:
            ob.heartbeat(self.tmp.name, 's2', 't2')
        due.assert_not_called()
        # The existing heartbeat source places the trigger after the drives guard.
        text = Path(ob.__file__).read_text()
        part = text.split('def heartbeat(', 1)[1].split('def ', 1)[0]
        self.assertLess(part.index('if not out["drives"]'), part.index('machine_health.start_due'))

    def test_nightly_wiring_runs_even_before_skipped_learning(self):
        import herdr_update
        spec = importlib.util.spec_from_file_location('nightly_under_test', Path(__file__).with_name('nightly_learning.py'))
        n = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(n)
        calls = []
        import deps_update
        import usage_history
        # Left real until 25 Dec 2026: each run of this test asked for upgrades and wrote into his own KPI logs.
        kpis = [patch.object(n, name, return_value='test') for name in dir(n) if name.endswith('_kpi')]
        self.assertGreater(len(kpis), 3)
        for real in [*kpis, patch.object(n, 'database_night', return_value='test'), patch.object(deps_update, 'nightly', return_value='test'), patch.object(usage_history, 'nightly', return_value='test'),
                     patch.object(n.subprocess, 'run', side_effect=AssertionError('the test started a real program'))]:
            real.start()
            self.addCleanup(real.stop)
        with patch.object(herdr_update, 'scheduled', side_effect=lambda: calls.append('update') or {'status': 'test'}), \
                patch.object(h, 'start_due', side_effect=lambda *a, **k: calls.append('health')), \
                patch.object(n, 'learn', side_effect=lambda *a: calls.append('learn') or 0), \
                patch.object(n, 'cleanup', return_value='ok'):
            n.run('launchd')
        self.assertEqual(calls, ['update', 'health', 'learn'])

    def test_docker_firewall_finding_and_telemetry_row_never_raise(self):
        base = {'herdr_available': True, 'logs': {}, 'auth': {}, 'memory': {'ram_gib': 16, 'mem_available_gib': 8}}
        rows = {'vps': dict(base, docker_firewall='active', docker_public_binds=3),
                'lan': dict(base, docker_firewall='no-passwordless-sudo', docker_public_binds=1),
                'quiet': dict(base, docker_firewall='no-passwordless-sudo', docker_public_binds=0),
                'mac': dict(base, docker_firewall=None)}
        self.assertEqual([(f['machine'], f['kind']) for f in h.findings(rows)], [('lan', 'docker-firewall')])
        log = Path(self.tmp.name) / 'orchestrator-log.jsonl'
        import orchestrator_log
        with patch.object(orchestrator_log, 'log_path', return_value=str(log)):
            h.record_docker_firewall(rows)
            h.record_docker_firewall({'mac': dict(base, docker_firewall=None)})
        written = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(r['t'], r['docker_machines'], r['unprotected']) for r in written], [('docker-firewall', 3, 1)])
        self.assertRegex(written[0]['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')  # the log's ISO-Z text, never epoch
        with patch.object(orchestrator_log, '_append', side_effect=OSError('disk full')):
            h.record_docker_firewall(rows)


if __name__ == '__main__':
    unittest.main()
