"""Offline tests: the household modules, Apple signing, and the iPhone are all replaced."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch


class ProbeError(Exception):
    pass


def atomic_json(path, value):
    path.write_text(json.dumps(value))


sys.modules['inspect_package'] = types.SimpleNamespace(compare_payload=Mock(), inspect_package=Mock())
sys.modules['morning_probe'] = types.SimpleNamespace(HAClient=Mock(), ProbeError=ProbeError, calendar_guard=Mock())
sys.modules['renew_signing'] = types.SimpleNamespace(atomic_json=atomic_json, is_night=Mock(), quiet_hours=Mock())
import renew

NOW = datetime(2026, 12, 23, 8, tzinfo=timezone.utc)
ANISETTE = ('[INFO] Restoring session\nError: Anisette error: anisette request failed; please try again later: '
            'error sending request for url (https://ani.example/v3/client_info): error trying to connect: '
            'operation timed out\n\nCaused by:\n    operation timed out\n')


class RenewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        (self.work/'token').write_text('t')
        self.config = {'calendar_token_file': str(self.work/'token'), 'shared_lock': str(self.work/'shared'),
                       'apple_roots': 'roots'}
        self.ha = Mock()
        self.clock = Mock(return_value=NOW)
        self.night = Mock(return_value=False)
        self.quiet = Mock(return_value=False)
        self.calendar = Mock()
        for name, value in dict(WORK=self.work, STATE=self.work/'status.json', now=self.clock, is_night=self.night,
                                quiet_hours=self.quiet, HAClient=Mock(return_value=self.ha),
                                calendar_guard=self.calendar, configuration=lambda: self.config).items():
            patcher = patch.object(renew, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def installed(self, backgrounded=True, path='/old'):
        return {'build_version': '29', 'bundle_path': path, 'container_path': '/data', 'preferences_sha256': 'p',
                'lifecycle': {'build': '29', 'backgrounded': backgrounded}}

    def run_job(self, hours_left, backgrounded=True, sign=None, **extra):
        ipa = self.work/'release'
        ipa.write_bytes(b'ipa')
        sha = renew.digest(ipa)
        ipa.replace(self.work/(sha + '.ipa'))
        if not renew.STATE.exists():
            atomic_json(renew.STATE, dict(
                manifest={'sha256': sha, 'build_version': '29'}, installed=self.installed(backgrounded),
                expires_at=(NOW + timedelta(hours=hours_left)).isoformat(), **extra))
        upgraded = []

        def phone(config, upgrade=None):
            if upgrade:
                upgraded.append(upgrade)
            return self.installed(backgrounded, '/new' if upgraded else '/old')

        def signed(*_):
            (self.work/'candidate.ipa').write_bytes(b'signed')
            return self.work/'candidate.ipa'

        self.sign = Mock(side_effect=sign or signed)
        meta = {'expires_at': (self.clock() + timedelta(days=7)).isoformat()}
        with patch.object(renew, 'phone', phone), patch.object(renew, 'sign', self.sign), \
                patch.object(renew, 'package_info', return_value=('29', {})), \
                patch.object(renew.verifier, 'inspect_package', return_value=meta), \
                patch.object(sys, 'argv', ['renew.py']), patch('builtins.print'):
            try:
                renew.main()
            except SystemExit:
                pass
        return json.loads(renew.STATE.read_text()), upgraded

    def test_background_receipt_renews_without_override(self):
        state, upgraded = self.run_job(100)
        self.assertEqual(state['last_result'], 'installed_verified')
        self.assertEqual(len(upgraded[0]), 3)

    def test_stale_receipt_waits_then_is_ignored_near_expiry(self):
        for hours, night, installs in ((100, True, False), (60, False, False), (60, True, True),
                                       (20, False, True), (-100, False, True)):
            with self.subTest(hours=hours, night=night):
                renew.STATE.unlink(missing_ok=True)
                self.night.return_value = night
                state, upgraded = self.run_job(hours, backgrounded=False)
                self.assertEqual(state['last_result'], 'installed_verified' if installs else 'deferred')
                self.assertEqual([u[3:] for u in upgraded], [('ignore-receipt',)] if installs else [])
                self.assertEqual(self.sign.called, installs)

    def test_network_failure_backs_off_and_recovers(self):
        state, _ = self.run_job(100, sign=renew.SigningRetry('network'))
        self.assertNotIn('signing_blocked', state)
        self.clock.return_value = NOW + timedelta(hours=2)
        state, _ = self.run_job(100)
        self.sign.assert_not_called()
        self.assertEqual(state['last_result'], 'waiting_to_retry_signing')
        self.clock.return_value = NOW + timedelta(hours=3)
        state, _ = self.run_job(100, sign=renew.SigningRetry('network'))
        self.assertEqual(datetime.fromisoformat(state['signing_retry']['after']), NOW + timedelta(hours=9))
        self.clock.return_value = NOW + timedelta(hours=9)
        state, _ = self.run_job(100)
        self.assertEqual(state['last_result'], 'installed_verified')
        self.assertNotIn('signing_retry', state)

    def test_pause_is_capped(self):
        state = {'signing_retry': {'failures': 9}}
        renew.schedule_retry(state)
        self.assertEqual(datetime.fromisoformat(state['signing_retry']['after']), NOW + timedelta(hours=12))

    def test_apple_refusal_stays_blocked_and_alerts_once_a_day(self):
        state, _ = self.run_job(100, sign=renew.SigningFailed('Apple signing failed'))
        self.assertEqual(state['signing_blocked'], 'Apple signing failed')
        for hours, alerts in ((1, 1), (25, 2)):
            self.clock.return_value = NOW + timedelta(hours=hours)
            self.run_job(100)
            self.sign.assert_not_called()
            self.assertEqual(self.ha._request.call_count, alerts)

    def test_only_network_errors_are_retryable(self):
        self.assertTrue(renew.network_failure(ANISETTE))
        self.assertTrue(renew.network_failure('Error: Anisette error: Invalid argument anisette server returned HTTP 503 '
                                              'Service Unavailable; please try again later\n'))
        for log in ('', 'operation timed out', 'Error: anisette server returned HTTP 429',
                    'Error: Apple returned HTTP 503', 'Error: SRP login failed: 403', 'Error: Account locked',
                    'Error: error sending request: HTTP 429 Too Many Requests',
                    ANISETTE + 'Error: Apple returned 8220 no devices'):
            with self.subTest(log=log):
                self.assertFalse(renew.network_failure(log))

    def test_real_sign_function_classifies_the_signer_log(self):
        (self.work/'renewal').mkdir()
        ipa = self.work/'x.ipa'
        ipa.write_bytes(b'ipa')
        config = dict(self.config, team_id='T', udid='U', bundle_id='B', signer_user='u', signer_executable='s',
                      signer_home=str(self.work))
        for log, expected in ((ANISETTE, renew.SigningRetry), ('Error: login refused 403\n', renew.SigningFailed)):
            def run(*_, stdout, **__):
                stdout.write(log)
                stdout.flush()
                return subprocess.CompletedProcess([], 1)
            with self.subTest(expected=expected), patch.object(renew.subprocess, 'run', run), \
                    patch.object(renew.os, 'chown'), patch.object(renew.pwd, 'getpwnam', return_value=Mock(pw_name='u')), \
                    patch.object(renew, 'api', return_value={'a': {'team_id': 'T', 'email': 'e'}}), \
                    self.assertRaises(expected):
                renew.sign(ipa, config)

    def test_quiet_hours_and_shabbat_hold_alerts(self):
        self.quiet.return_value = True
        state = {'expires_at': NOW.isoformat()}
        renew.alert(state, 'deferred', self.config)
        self.quiet.return_value = False
        self.calendar.side_effect = ProbeError('Issur Melacha')
        with patch('builtins.print'):
            renew.alert(state, 'deferred', self.config)
        self.ha._request.assert_not_called()
        self.assertNotIn('alerted_at', state)
        self.calendar.side_effect = None
        renew.alert(state, 'deferred', self.config)
        self.ha._request.assert_called_once()

    def test_refused_home_assistant_login_is_not_repeated(self):
        state = {'expires_at': NOW.isoformat(), 'signing_blocked': 'Home Assistant returned HTTP 401.'}
        renew.alert(state, 'signing_blocked', self.config)
        self.calendar.assert_not_called()
        self.calendar.side_effect = ProbeError('Home Assistant returned HTTP 401.')
        state = {'expires_at': NOW.isoformat()}
        with patch('builtins.print'):
            renew.alert(state, 'deferred', self.config)
            renew.alert(state, 'deferred', self.config)
        self.calendar.assert_called_once()


if __name__ == '__main__':
    unittest.main()
