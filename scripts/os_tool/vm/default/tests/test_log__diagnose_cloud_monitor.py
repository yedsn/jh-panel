import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'log__diagnose_cloud_monitor.py'
SPEC = importlib.util.spec_from_file_location('cloud_monitor', SCRIPT)
MONITOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MONITOR)

CONNECTION = (None, {}, 'http://es:9200')
DEFAULT = 'filebeat-8.11.3'
ROUTE = 'host-pve-h-comp09-ijq8-filebeat-recovery-%{+yyyy.MM}'
RAW = (
    'output.elasticsearch:\n'
    '  indices:\n'
    '    - index: "host-pve-h-comp09-ijq8-system-status-%{+yyyy.MM}"\n'
    '      when.equals:\n'
    '        log_index: "host-pve-system-status"\n'
    '  # Other settings remain untouched.\n'
    '  preset: balanced\n'
)
EXPORTED = (
    'output:\n'
    '  elasticsearch:\n'
    '    indices:\n'
    '    - index: host-pve-h-comp09-ijq8-system-status-%{+yyyy.MM}\n'
    '      when:\n'
    '        equals:\n'
    '          log_index: host-pve-system-status\n'
    '    preset: balanced\n'
)
ES = MONITOR.config_block(MONITOR.config_block(EXPORTED, 'output'), 'elasticsearch', 2)
CORRUPTED = {
    'current_state': 'unassigned', 'can_allocate': 'no',
    'node_allocation_decisions': [{'store': {'in_sync': True, 'store_exception': {
        'type': 'e_o_f_exception', 'reason': 'read past EOF: segments_fly',
    }}}],
}


class RecoveryRouteTests(unittest.TestCase):
    def test_append_preserves_existing_rule_comments_and_next_key(self):
        self.assertEqual(MONITOR.recovery_route(EXPORTED, ES), ROUTE)
        changed = MONITOR.append_recovery_route(RAW, ROUTE)
        rule = f'    - index: "{ROUTE}"\n'
        self.assertEqual(changed.replace(rule, ''), RAW)
        self.assertLess(changed.index('log_index:'), changed.index(rule))
        self.assertLess(changed.index(rule), changed.index('  preset:'))

    def test_exported_and_missing_indices_layout(self):
        changed = MONITOR.append_recovery_route(EXPORTED, ROUTE, exported=True)
        self.assertIn(f'    - index: {ROUTE}\n    preset:', changed)
        es = MONITOR.config_block(MONITOR.config_block(changed, 'output'), 'elasticsearch', 2)
        with patch.object(MONITOR, 'run') as run:
            self.assertIsNone(MONITOR.default_filebeat_target(es))
            run.assert_not_called()
        self.assertEqual(MONITOR.append_recovery_route('output.elasticsearch:\n  preset: balanced', ROUTE),
                         f'output.elasticsearch:\n  preset: balanced\n  indices:\n    - index: "{ROUTE}"\n')
        with self.assertRaises(ValueError):
            MONITOR.append_recovery_route('output.elasticsearch:\n  indices: ["other"]\n', ROUTE)

    def test_corrupt_in_sync_copy_is_not_healthy_but_another_copy_may_be(self):
        self.assertTrue(MONITOR.lost_primary(CORRUPTED))
        healthy_copy = dict(CORRUPTED, node_allocation_decisions=[
            *CORRUPTED['node_allocation_decisions'], {'store': {'in_sync': True}},
        ])
        self.assertFalse(MONITOR.lost_primary(healthy_copy))
        self.assertFalse(MONITOR.lost_primary(dict(CORRUPTED, can_allocate='yes')))

    def test_test_config_failure_leaves_original_in_place(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / 'filebeat.yml'
            path.write_text(RAW)
            with patch.object(MONITOR, 'run', return_value=(1, 'invalid config')) as run:
                with self.assertRaisesRegex(ValueError, '候选配置校验失败'):
                    MONITOR.apply_filebeat_route(path, ['-c', str(path)], EXPORTED, ROUTE)
                self.assertEqual(run.call_count, 1)
            self.assertEqual(path.read_text(), RAW)

    def test_failed_service_restart_rolls_back_and_keeps_private_backup(self):
        with tempfile.TemporaryDirectory() as work, contextlib.redirect_stdout(io.StringIO()):
            path = Path(work) / 'filebeat.yml'
            path.write_text(RAW)
            new_export = MONITOR.append_recovery_route(EXPORTED, ROUTE, exported=True)
            with patch.object(MONITOR, 'run', side_effect=[
                (0, 'Config OK'), (0, new_export), (1, 'restart failed'), (1, ''), (0, ''), (0, ''),
            ]) as run:
                self.assertFalse(MONITOR.apply_filebeat_route(path, ['-c', str(path)], EXPORTED, ROUTE))
                self.assertEqual(sum(call.args[0][1] == 'restart' for call in run.call_args_list), 2)
            self.assertEqual(path.read_text(), RAW)
            backup, = path.parent.glob('filebeat.yml.bak.*')
            self.assertEqual(backup.read_text(), RAW)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)


class BatchRepairTests(unittest.TestCase):
    def test_missing_monitor_streams_do_not_skip_other_index_checks(self):
        with contextlib.redirect_stdout(io.StringIO()), \
             patch.object(MONITOR, 'es_connections', return_value=[CONNECTION]), \
             patch.object(MONITOR, 'es_request', side_effect=[({'status': 'red'}, None), (None, 404)]), \
             patch.object(MONITOR, 'report_kibana_task_indices', return_value=1) as kibana, \
             patch.object(MONITOR, 'repair_filebeat_default', return_value=0) as beat:
            config = Path('filebeat.yml')
            self.assertEqual(MONITOR.batch_repair(EXPORTED, config, (), False), 1)
            kibana.assert_called_once_with(CONNECTION)
            beat.assert_called_once_with(CONNECTION, EXPORTED, ES, config, (), False)

    def test_filebeat_without_tty_only_displays_the_route_even_with_apply(self):
        with contextlib.redirect_stdout(io.StringIO()) as output, \
             patch.object(MONITOR, 'default_filebeat_target', return_value=DEFAULT), \
             patch.object(MONITOR, 'write_index_health', return_value={'status': 'red'}), \
             patch.object(MONITOR, 'unavailable_primaries', return_value=[0]), \
             patch.object(MONITOR, 'primary_allocation', return_value=(CORRUPTED, None)), \
             patch.object(MONITOR, 'es_request', return_value=({'indices': [{'name': DEFAULT}]}, None)), \
             patch.object(MONITOR, 'filebeat_recovery_preflight', return_value=None), \
             patch.object(MONITOR.sys.stdin, 'isatty', return_value=False), \
             patch.object(MONITOR, 'apply_filebeat_route') as apply:
            self.assertEqual(MONITOR.repair_filebeat_default(CONNECTION, EXPORTED, ES, Path('filebeat.yml'), (), True), 0)
            self.assertIn(ROUTE, output.getvalue())
            apply.assert_not_called()

    def test_filebeat_permissions_failure_prevents_apply(self):
        with contextlib.redirect_stdout(io.StringIO()) as output, \
             patch.object(MONITOR, 'default_filebeat_target', return_value=DEFAULT), \
             patch.object(MONITOR, 'write_index_health', return_value={'status': 'red'}), \
             patch.object(MONITOR, 'unavailable_primaries', return_value=[0]), \
             patch.object(MONITOR, 'primary_allocation', return_value=(CORRUPTED, None)), \
             patch.object(MONITOR, 'es_request', side_effect=[
                 ({'indices': [{'name': DEFAULT}]}, None), ({'template': {}}, None), (None, 403),
             ]), patch.object(MONITOR, 'apply_filebeat_route') as apply:
            result = MONITOR.repair_filebeat_default(CONNECTION, EXPORTED, ES, Path('filebeat.yml'), (), True)
            self.assertEqual(result, 1)
            self.assertIn(ROUTE, output.getvalue())
            self.assertIn('403', output.getvalue())
            apply.assert_not_called()

    def test_kibana_system_index_guidance_is_read_only(self):
        current = '.kibana_task_manager_8.11.3_001'
        old = '.kibana_task_manager_7.17.0_001'
        with contextlib.redirect_stdout(io.StringIO()) as output, patch.object(MONITOR, 'es_request', side_effect=[
            ({'indices': {current: {'status': 'red'}, old: {'status': 'red'}}}, None),
            ({current: {'aliases': {'.kibana_task_manager': {}}}}, None),
        ]) as request, patch.object(MONITOR, 'unavailable_primaries', return_value=[0]), \
            patch.object(MONITOR, 'primary_allocation', return_value=(CORRUPTED, None)):
            self.assertEqual(MONITOR.report_kibana_task_indices(CONNECTION), 1)
            self.assertIn('expand_wildcards=open,hidden', request.call_args_list[0].args[1])
            self.assertTrue(all(call.kwargs.get('method', 'GET') == 'GET' for call in request.call_args_list))
        self.assertIn('当前任务索引', output.getvalue())
        self.assertIn('可能是历史索引', output.getvalue())
        self.assertIn('feature_states', output.getvalue())


class DirectPrimaryTests(unittest.TestCase):
    def test_es_host_mode_does_not_call_filebeat_or_require_root(self):
        argv = [str(SCRIPT), '--es-primary', DEFAULT, '--es-url', 'http://127.0.0.1:9200']
        with patch.object(MONITOR.sys, 'argv', argv), patch.object(MONITOR.os, 'geteuid', return_value=1000), \
             patch.object(MONITOR, 'filebeat_process') as filebeat, \
             patch.object(MONITOR, 'direct_es_connection', return_value=CONNECTION), \
             patch.object(MONITOR, 'repair_es_primary', return_value=0) as repair:
            self.assertEqual(MONITOR.main(), 0)
            filebeat.assert_not_called()
            repair.assert_called_once_with(CONNECTION, DEFAULT, False)

    def test_corrupt_copy_never_submits_reroute(self):
        with contextlib.redirect_stdout(io.StringIO()) as output, \
             patch.object(MONITOR, 'es_request', side_effect=[
                 ({'cluster_uuid': 'cluster'}, None), ({'indices': [{'name': DEFAULT}]}, None),
             ]) as request, patch.object(MONITOR, 'write_index_health', return_value={'status': 'red'}), \
             patch.object(MONITOR, 'unavailable_primaries', return_value=[0]), \
             patch.object(MONITOR, 'primary_allocation', return_value=(CORRUPTED, None)):
            self.assertEqual(MONITOR.repair_es_primary(CONNECTION, DEFAULT, True), 1)
            self.assertEqual(request.call_count, 2)
            self.assertIn('没有可安全重试的副本', output.getvalue())

    def test_healthy_copy_retries_after_preview_and_confirmation(self):
        healthy_copy = {'can_allocate': 'no', 'current_state': 'unassigned', 'node_allocation_decisions': [
            {'store': {'in_sync': True}, 'deciders': [{'decision': 'NO', 'decider': 'max_retry'}]},
        ]}
        preview = {'state': {'routing_table': {'indices': {DEFAULT: {'shards': {
            '0': [{'primary': True, 'state': 'INITIALIZING'}],
        }}}}}}
        responses = [
            ({'cluster_uuid': 'cluster'}, None), ({'indices': [{'name': DEFAULT}]}, None), (preview, None),
            ({'cluster_uuid': 'cluster'}, None), ({'acknowledged': True}, None),
            ({'indices': {DEFAULT: {'status': 'yellow'}}}, None),
        ]
        with contextlib.redirect_stdout(io.StringIO()), patch.object(MONITOR, 'es_request', side_effect=responses) as request, \
             patch.object(MONITOR, 'write_index_health', return_value={'status': 'red'}), \
             patch.object(MONITOR, 'unavailable_primaries', return_value=[0]), \
             patch.object(MONITOR, 'primary_allocation', return_value=(healthy_copy, None)) as explain, \
             patch.object(MONITOR.sys.stdin, 'isatty', return_value=True), \
             patch.object(MONITOR, 'confirm_repair', return_value=True):
            self.assertEqual(MONITOR.repair_es_primary(CONNECTION, DEFAULT, True), 0)
            self.assertEqual(explain.call_count, 2)
        posts = [call.args[1] for call in request.call_args_list if call.kwargs.get('method') == 'POST']
        self.assertIn('dry_run=true', posts[0])
        self.assertEqual(posts[1], '/_cluster/reroute?retry_failed=true&metric=none')


class RecoveryVerificationTests(unittest.TestCase):
    def test_requires_all_three_signals_and_deduplicates_log_sources(self):
        def entry(stamp, acked, active):
            return {'@timestamp': stamp, 'monitoring': {'metrics': {'libbeat': {
                'output': {'events': {'acked': acked}}, 'pipeline': {'events': {'active': active}},
            }}}}

        for output_ack, later_active, hit, result in [(5, 7, True, 0), (0, 7, True, 1), (5, 12, True, 1), (5, 7, False, 1)]:
            with self.subTest(acked=output_ack, active=later_active, hit=hit), contextlib.redirect_stdout(io.StringIO()) as output, \
                 patch.object(MONITOR, 'filebeat_process', return_value=(Path('/proc/123'), {})), \
                 patch.object(MONITOR, 'monotonic', side_effect=[0, 1, 2, 3, 30, 30]), patch.object(MONITOR, 'sleep'), \
                 patch.object(MONITOR, 'recent_filebeat_logs', return_value=[
                     (100, 'journal', entry('t1', 0, 12)), (130, 'journal', entry('t2', output_ack, later_active)),
                     (130, 'file', entry('t2', output_ack, later_active)),
                 ]), patch.object(MONITOR, 'es_request', return_value=(
                     {'hits': {'hits': [{'_source': {'@timestamp': 'new'}}] if hit else []}}, None,
                 )) as request:
                self.assertEqual(MONITOR.verify_filebeat_recovery(CONNECTION, 'test-logs-*', 'test-host', Path('/tmp'), 30), result)
                self.assertEqual('已恢复' in output.getvalue(), result == 0)
                if result == 0:
                    self.assertIn('acked 增加 5', output.getvalue())
                    self.assertIn('12 → 7', output.getvalue())
                self.assertIn('test-host', str(request.call_args.args[2]))


if __name__ == '__main__':
    unittest.main()
