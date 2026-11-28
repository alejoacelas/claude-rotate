"""Exercise the executable as a PATH shim, without credentials, network or model calls."""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


LAUNCHER = Path(__file__).with_name('claude_rotate.py').resolve()


class LauncherTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        primary = self.home / '.claude'
        primary.mkdir()
        (primary / 'settings.json').write_text('{"model":"fable"}')
        self.second = self.home / '.claude-second'
        self.second.mkdir()
        self.cwd = self.home / 'my-code'
        self.cwd.mkdir()
        self.binary = self.home / 'native-claude'
        self.binary.write_text(f'#!{sys.executable}\n' + '''
import json, os, sys
from pathlib import Path
label = Path(os.environ.get('CLAUDE_CONFIG_DIR', '.claude-primary')).name.split('-')[-1]
if sys.argv[-1:] == ['/usage']:
    assert '--safe-mode' in sys.argv and '--no-session-persistence' in sys.argv
    home = Path.home()
    replacement = home / (label + '-next-plan')
    if replacement.exists():
        profile = home if label == 'primary' else home / ('.claude-' + label)
        replacement.replace(profile / '.claude.json')
    print((Path.home() / (label + '-usage')).read_text())
else:
    print(json.dumps([label, sys.argv[1:], os.environ.get('CLAUDE_CODE_OAUTH_TOKEN')]))
''')
        self.binary.chmod(0o700)
        self.env = {'PATH': os.environ['PATH'], 'HOME': str(self.home),
                    'CLAUDE_ROTATE_BIN': str(self.binary), 'CLAUDE_ROTATE_FRESH_SECONDS': '0'}
        self.plan('primary', 'ultra')
        self.plan('second', 'ultra')
        self.usage('primary', weekly=40, fable=60)
        self.usage('second', weekly=10, fable=90)

    def plan(self, label, name, *, next_probe=False):
        organization, tier = {'free': ('claude_free', None), 'pro': ('claude_pro', None),
                              'max': ('claude_max', 'default_claude_max_5x'),
                              'ultra': ('claude_max', 'default_claude_max_20x')}[name]
        profile = self.home if label == 'primary' else self.home / ('.claude-' + label)
        dest = self.home / (label + '-next-plan') if next_probe else profile / '.claude.json'
        dest.write_text(json.dumps({'oauthAccount': {'organizationType': organization,
                                                    'organizationRateLimitTier': tier}}))

    def usage(self, label, weekly, fable):
        reset = datetime.fromtimestamp(time.time() + 6 * 86400, timezone.utc).strftime('%b %d at %I:%M%p')
        (self.home / f'{label}-usage').write_text(
            f'Current week (all models): {weekly}% used · resets {reset} (UTC)\n'
            f'Current week (Fable): {fable}% used · resets {reset} (UTC)\n')

    def run_cli(self, *args):
        return subprocess.run([LAUNCHER, *args], cwd=self.cwd, env=self.env,
                              capture_output=True, text=True, timeout=10)

    def launched(self, *args):
        result = self.run_cli(*args)
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_defaults_flags_and_explicit_credentials(self):
        self.assertEqual(['primary', ['--no-chrome'], None], self.launched('--no-chrome'))
        self.assertEqual('second', self.launched('-p', '--tools', '', '--model', 'sonnet', 'work')[0])
        self.assertEqual('second', self.launched('--tools=', '-p', '--model=sonnet', 'work')[0])
        self.env['CLAUDE_ROTATE_MODE'] = 'auto'
        self.assertEqual('primary', self.launched('--chrome')[0])
        self.assertEqual('primary', self.launched('--mcp-config', 'tools.json')[0])
        self.assertEqual('primary', self.launched('--dangerously-skip-permissions', 'auth', 'status')[0])
        self.env['CLAUDE_CODE_OAUTH_TOKEN'] = 'fixture'
        self.assertEqual(['primary', ['-p', 'work'], 'fixture'],
                         self.launched('--rotate-code', '-p', 'work'))

    def test_model_capacity_selection_in_opted_in_projects(self):
        root_file = self.home / '.config/claude-rotate/code-roots'
        root_file.parent.mkdir(parents=True)
        root_file.write_text('~/my-code\n')
        self.assertEqual('primary', self.launched()[0])  # Fable is tight on second.
        self.assertEqual('second', self.launched('--model', 'sonnet')[0])
        self.env['CLAUDE_ROTATE_CODE_ROOTS'] = str(self.home / 'other')
        self.assertEqual('primary', self.launched('--model', 'sonnet')[0])
        self.assertEqual(['second', ['--model', 'sonnet'], None],
                         self.launched('--rotate-code', '--model', 'sonnet'))
        usage = self.home / 'second-usage'
        usage.write_text(usage.read_text() + 'Current session: 99% used · resets at 04:00\n')
        self.assertEqual('primary', self.launched('--rotate-code', '--model=sonnet')[0])

    def test_requested_connectors_pin_primary_in_code_workspace(self):
        self.env['CLAUDE_ROTATE_CODE_ROOTS'] = str(self.cwd)
        args = ['--model', 'fable', '--model=sonnet']
        self.assertEqual('second', self.launched(*args)[0])
        for rule in [('--allowedTools', 'Bash', 'mcp__claude_ai_Gmail__search'),
                     ('--tools=Read,mcp__claude-in-chrome__navigate',),
                     ('--allowed-tools', 'Read', '--allowed-tools=mcp__server__*'),
                     ('--tools', 'Read', 'Browser')]:
            with self.subTest(rule=rule):
                self.assertEqual('primary', self.launched(*args, *rule)[0])
        self.assertEqual('second', self.launched(*args, '--disallowedTools', 'mcp__hosted__*')[0])
        self.assertEqual('second', self.launched(*args, '--tools', 'Read', 'Bash')[0])

    def test_session_window_without_percentage_is_unknown(self):
        usage = self.home / 'second-usage'
        usage.write_text(usage.read_text() + 'Current session: resets at 04:00\n')
        result = self.run_cli('--rotate-code', '--model', 'sonnet')
        self.assertEqual(0, result.returncode)
        self.assertIn('second: unrecognized /usage row; starting on primary', result.stderr)
        self.assertEqual('primary', json.loads(result.stdout)[0])

    def test_unknown_and_exhausted_allowance(self):
        (self.home / 'second-usage').write_text('Account is signed out\n')
        result = self.run_cli('--rotate-code')
        self.assertEqual(0, result.returncode)
        self.assertIn('second: missing quota in /usage; starting on primary', result.stderr)
        self.usage('primary', 91, 0)
        self.usage('second', 100, 0)
        self.assertIn('no eligible allowance', self.run_cli('--rotate-code').stderr)

    def test_resume_and_continue_choose_existing_profile_without_probing(self):
        self.env['CLAUDE_ROTATE_CODE_ROOTS'] = str(self.cwd)
        session = str(uuid4())
        folder = self.second / 'projects' / re.sub('[^A-Za-z0-9]', '-', str(self.cwd))
        folder.mkdir(parents=True)
        (folder / f'{session}.jsonl').touch()
        (self.home / 'second-usage').unlink()
        self.assertEqual('second', self.launched('--resume', session)[0])
        self.assertEqual('second', self.launched('--continue')[0])
        self.assertEqual('primary', self.launched('--resume')[0])
        self.assertEqual('second', self.launched('--resume', session, '--chrome')[0])
        self.env['CLAUDE_ROTATE_MODE'] = 'second'
        result = self.run_cli('--resume', '--chrome')
        self.assertNotEqual(0, result.returncode)
        self.assertIn('session belongs to second', result.stderr)

    def test_rotate_all_file_chooses_by_allowance_scaled_by_plan_size(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        bb = ('--chrome', '--settings', '{}', '--plugin-dir', 'x', '--model', 'sonnet')
        self.assertEqual('second', self.launched(*bb, '--session-id', str(uuid4()))[0])
        self.plan('second', 'max')  # 90 * 5 < (60 - 10) * 10
        self.assertEqual('primary', self.launched(*bb)[0])
        self.usage('primary', weekly=97, fable=70)
        self.assertEqual('second', self.launched(*bb)[0])
        session = str(uuid4())
        folder = self.home / '.claude/projects/any'
        folder.mkdir(parents=True)
        (folder / f'{session}.jsonl').touch()
        self.assertEqual('primary', self.launched(*bb, '--resume', session)[0])
        self.assertEqual('primary', self.launched('auth', 'status')[0])
        self.env['CLAUDE_ROTATE_MODE'] = 'primary'
        self.assertEqual('primary', self.launched(*bb)[0])
        del self.env['CLAUDE_ROTATE_MODE']
        (config / 'rotate-all').unlink()
        self.assertEqual('primary', self.launched(*bb)[0])


    def test_failed_usage_check_uses_last_reading_then_fails_without_one(self):
        args = ('--rotate-code', '--model', 'sonnet')
        self.assertEqual('second', self.launched(*args)[0])
        (self.home / 'second-usage').write_text('What is contributing to your usage?\n')
        del self.env['CLAUDE_ROTATE_FRESH_SECONDS']
        self.assertEqual('second', self.launched(*args)[0])  # Reading is minutes old.
        saved = self.home / '.local/state/claude-rotate/usage-second-sonnet'
        snapshot = json.loads(saved.read_text())
        snapshot['checked_at'] = time.time() - 3600
        saved.write_text(json.dumps(snapshot))
        result = self.run_cli(*args)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn('using the reading from 60 minutes ago', result.stderr)
        snapshot['checked_at'] = time.time() - 7 * 3600
        saved.write_text(json.dumps(snapshot))
        result = self.run_cli(*args)
        self.assertEqual('primary', json.loads(result.stdout)[0])
        self.assertIn('second: missing quota in /usage; starting on primary', result.stderr)

    def test_bb_block_overrides_cached_usage_until_reset(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        del self.env['CLAUDE_ROTATE_FRESH_SECONDS']
        args = ('--chrome', '--settings', '{}', '--model', 'sonnet', '--session-id', str(uuid4()))
        self.assertEqual('second', self.launched(*args)[0])
        journal = self.second / 'projects/work' / f'{uuid4()}.jsonl'
        journal.parent.mkdir(parents=True)
        now = time.time()
        row = {'type': 'assistant', 'entrypoint': 'sdk-cli', 'error': 'rate_limit',
               'timestamp': datetime.fromtimestamp(now, timezone.utc).isoformat(),
               'quotaLimits': {'status': 'rejected', 'resetsAt': now + 3600, 'rateLimitType': 'five_hour'}}
        journal.write_text(json.dumps(row) + '\n')
        self.assertEqual('primary', self.launched(*args)[0])
        saved = self.home / '.local/state/claude-rotate/usage-second-sonnet'
        snapshot = json.loads(saved.read_text())
        snapshot['checked_at'] = now - 20
        saved.write_text(json.dumps(snapshot))
        row['timestamp'] = datetime.fromtimestamp(now - 10, timezone.utc).isoformat()
        row['quotaLimits']['resetsAt'] = now - 1
        journal.write_text(json.dumps(row) + '\n')
        self.assertEqual('second', self.launched(*args)[0])
        self.assertGreater(json.loads(saved.read_text())['checked_at'], now)
        row['quotaLimits']['resetsAt'] = now + 3600
        journal.write_text(json.dumps(row) + '\n')
        self.assertEqual('second', self.launched(*args)[0])  # Old rejection predates the newer reading.

    def test_usage_window_reset_refreshes_fresh_cache(self):
        del self.env['CLAUDE_ROTATE_FRESH_SECONDS']
        now = time.time()
        reset = datetime.fromtimestamp(now - 60, timezone.utc).strftime('%b %d, %I:%M%p')
        usage = self.home / 'second-usage'
        usage.write_text(usage.read_text() + f'Current session: 100% used · resets {reset} (UTC)\n')
        args = ('--rotate-code', '--model', 'sonnet')
        self.assertEqual('primary', self.launched(*args)[0])
        self.usage('second', weekly=10, fable=90)
        self.assertEqual('second', self.launched(*args)[0])

    def test_prefer_file_keeps_an_account_until_it_runs_low(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        self.plan('second', 'max')
        args = ('--rotate-code', '--model', 'sonnet')
        self.assertEqual('primary', self.launched(*args)[0])
        (config / 'prefer').write_text('second\n')
        self.assertEqual('second', self.launched(*args)[0])
        self.usage('second', weekly=96, fable=0)
        self.assertEqual('primary', self.launched(*args)[0])

    def test_third_competes_by_plan_size_and_keeps_its_sessions(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        args = ('--chrome', '--settings', '{}', '--model', 'sonnet')
        self.plan('second', 'max')
        self.assertEqual('primary', self.launched(*args)[0])  # Third has no profile yet.
        third = self.home / '.claude-third'
        third.mkdir()
        self.plan('third', 'max')
        self.usage('third', 6, 6)
        self.assertEqual('primary', self.launched(*args)[0])  # 500 beats 470.
        self.usage('primary', 87, 87)
        self.usage('second', 100, 100)
        self.assertEqual('third', self.launched(*args)[0])
        self.usage('third', 100, 100)
        self.assertEqual('primary', self.launched(*args)[0])
        session = str(uuid4())
        folder = third / 'projects' / re.sub('[^A-Za-z0-9]', '-', str(self.cwd))
        folder.mkdir(parents=True)
        (folder / f'{session}.jsonl').touch()
        self.assertEqual('third', self.launched(*args, '--resume', session)[0])
        self.assertEqual('third', self.launched(*args, '--continue')[0])
        self.env['CLAUDE_ROTATE_MODE'] = 'third'
        self.assertEqual('third', self.launched(*args)[0])

    def test_upgrade_refreshes_blocked_account_before_old_reset(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        self.plan('second', 'max')
        del self.env['CLAUDE_ROTATE_FRESH_SECONDS']
        args = ('--chrome', '--settings', '{}', '--model', 'sonnet')
        self.assertEqual('primary', self.launched(*args)[0])
        now = time.time()
        journal = self.second / 'projects/work' / f'{uuid4()}.jsonl'
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({
            'type': 'assistant', 'error': 'rate_limit',
            'timestamp': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'quotaLimits': {'status': 'rejected', 'resetsAt': now + 3600, 'rateLimitType': 'five_hour'},
        }) + '\n')
        saved = self.home / '.local/state/claude-rotate/usage-second-sonnet'
        snapshot = json.loads(saved.read_text())
        snapshot['checked_at'] = now - 301
        saved.write_text(json.dumps(snapshot))
        self.plan('second', 'ultra', next_probe=True)
        self.assertEqual('second', self.launched(*args)[0])
        self.assertEqual('ultra', json.loads(saved.read_text())['plan'])

    def test_cancelled_plan_can_leave_and_rejoin_rotation(self):
        args = ('--rotate-code', '--model', 'sonnet')
        self.assertEqual('second', self.launched(*args)[0])
        self.plan('second', 'free', next_probe=True)
        (self.home / 'second-usage').write_text('No paid subscription\n')
        self.assertEqual('primary', self.launched(*args)[0])
        self.plan('second', 'max', next_probe=True)
        self.usage('second', 5, 5)
        self.assertEqual('primary', self.launched(*args)[0])  # Max has less than primary.
        self.plan('second', 'ultra', next_probe=True)
        self.assertEqual('second', self.launched(*args)[0])

    def test_pro_only_joins_for_models_with_included_usage(self):
        self.plan('second', 'pro')
        self.usage('primary', 100, 100)
        self.assertEqual('second', self.launched('--rotate-code', '--model', 'sonnet')[0])
        result = self.run_cli('--rotate-code', '--model', 'fable')
        self.assertNotEqual(0, result.returncode)
        self.assertIn('no eligible allowance', result.stderr)

    def test_default_fable_uses_another_account_then_opus(self):
        self.usage('primary', 20, 10)
        self.usage('second', 1, 90)
        self.assertEqual(['primary', [], None], self.launched('--rotate-code'))
        self.usage('primary', 20, 91)
        self.assertEqual(['second', ['--model', 'opus', '--', 'prompt'], None],
                         self.launched('--rotate-code', '--', 'prompt'))
        self.usage('second', 1, 89)
        self.assertEqual(['second', [], None], self.launched('--rotate-code'))

    def test_bb_fable_alias_can_switch_but_concrete_model_stays_pinned(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        self.env['BB_THREAD_ID'] = 'thr_fixture'
        self.usage('primary', 20, 91)
        self.usage('second', 1, 95)
        with (self.home / 'second-usage').open('a') as usage:
            usage.write('Current week (Opus): 100% used\n')
        args = ('--settings', '{}', '--session-id', str(uuid4()))
        self.assertEqual(['primary', [*args, '--model=opus'], None],
                         self.launched(*args, '--model=fable'))
        self.assertEqual(['second', [*args, '--model=claude-fable-5-2'], None],
                         self.launched(*args, '--model=claude-fable-5-2'))
        del self.env['BB_THREAD_ID']
        self.assertEqual(['second', [*args, '--model=fable'], None],
                         self.launched(*args, '--model=fable'))

    def test_pool_pause_skips_account_selection_but_keeps_transcript_lookup(self):
        config = self.home / '.config/claude-rotate'
        config.mkdir(parents=True)
        (config / 'rotate-all').touch()
        pause = config / 'paused-for-bb-pool'
        pause.touch()
        session = str(uuid4())
        folder = self.second / 'projects/work'
        folder.mkdir(parents=True)
        (folder / f'{session}.jsonl').touch()
        self.assertEqual(['primary', ['--model=sonnet'], None], self.launched('--rotate-code', '--model=sonnet'))
        self.assertEqual('second', self.launched('--resume', session)[0])
        self.env['CLAUDE_CODE_OAUTH_TOKEN'] = 'fixture'
        self.assertEqual('primary', self.launched('--resume', session)[0])
        self.env.update(BB_THREAD_ID='thr_fixture', CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST='1',
                        ANTHROPIC_BASE_URL='https://pool.example.invalid')
        self.assertEqual(['second', ['--resume', session], 'fixture'], self.launched('--resume', session))
        self.assertEqual(['primary', ['--model=sonnet'], 'fixture'], self.launched('--model=sonnet'))
        del self.env['CLAUDE_CODE_OAUTH_TOKEN'], self.env['ANTHROPIC_BASE_URL']
        pause.unlink()
        self.assertEqual('second', self.launched('--model=sonnet')[0])


if __name__ == '__main__':
    unittest.main()
