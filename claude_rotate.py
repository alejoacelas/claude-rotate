#!/usr/bin/env python3
"""Choose a native Claude Code profile once, then replace this process with Claude."""

import fcntl
import json
import mmap
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# These select credentials, a non-default endpoint, or an already selected profile.
AUTH_ENV = (
    'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR',
    'CLAUDE_CODE_OAUTH_TOKEN_FD', 'CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR',
    'ANTHROPIC_API_KEY', 'ANTHROPIC_API_KEY_FD', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
    'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
    'CLAUDE_CODE_USE_GATEWAY', 'CLAUDE_CODE_SIMPLE',
)
PRIMARY_FLAGS = {'--chrome', '--desktop', '--remote-control', '--cloud', '--environment',
                 '--mcp-config', '--settings', '--plugin-dir', '--plugin-url', '--file',
                 '--bare', '--from-pr', '--resume-session-at'}
SUBCOMMANDS = {'agents', 'attach', 'auth', 'auto-mode', 'config', 'doctor', 'gateway', 'help',
               'import', 'install', 'logs', 'mcp', 'plugin', 'plugins', 'purge', 'rc',
               'remote-control', 'respawn', 'rm', 'setup-token', 'stop', 'kill', 'ultrareview',
               'update', 'upgrade'}
# Parse just the native lines for these limits. Ignore dates, terminal color and the
# unrelated percentages in the recommendations printed below the quota section.
QUOTA_ROW = re.compile(r'^\s*(Current (?:week(?:\s*\([^)]+\))?|session))\s*:\s*'
                       r'(\d+(?:\.\d+)?)\s*%\s+used\b', re.I)
RESET = re.compile(r'\bresets\s+(?P<date>[A-Za-z]{3} \d{1,2}|\d{1,2}/\d{1,2})'
                   r'(?:,\s*| at )(?P<clock>\d{1,2}(?::\d{2})?\s*(?:am|pm)?)'
                   r'(?:\s*\((?P<zone>[^)]+)\))?\s*$', re.I)
SESSION_WINDOW = 'current session'
WEEKLY_WINDOW = 'current week (all models)'
FABLE_WINDOW = 'current week (fable)'
# Anthropic's published weekly allowances relative to Pro. Ultra retains the
# old Max 20x tier identifier in Claude Code's account metadata.
PLAN_SIZE = {'pro': 1, 'max': 5, 'ultra': 10}
FABLE_RESERVE = 10


class RoutingError(Exception):
    pass


@dataclass(frozen=True)
class Allowance:
    plan: str
    remaining: float
    fable_remaining: float | None = None


def option_value(args, *names):
    for i in reversed(range(len(args))):
        name, separator, value = args[i].partition('=')
        if name in names:
            if separator:
                return value
            if i + 1 < len(args) and not args[i + 1].startswith('-'):
                return args[i + 1]
    return None


def tool_values(args, names):
    """Native tool flags accept repeated, space-separated and comma-separated values."""
    collecting = False
    values = []
    for arg in args:
        if arg.startswith('-'):
            flag, separator, value = arg.partition('=')
            collecting = flag in names
            if collecting and separator:
                values.append(value)
        elif collecting:
            values.append(arg)
    return values


def needs_primary_tools(args):
    requested = tool_values(args, {'--tools', '--allowedTools', '--allowed-tools',
                                   '--permission-prompt-tool'})
    return any(re.search(r'(?:^|[\s,])(?:mcp(?:__|[.:*]|\b)|browser|chrome|claude-in-chrome|computer)',
                         value, re.I) for value in requested)


def in_code_root():
    configured = os.environ.get('CLAUDE_ROTATE_CODE_ROOTS')
    if configured is None:
        settings = Path.home() / '.config/claude-rotate/code-roots'
        if not settings.is_file():
            return False
        roots = [line.strip() for line in settings.read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
    else:
        roots = [root for root in configured.split(os.pathsep) if root]
    cwd = Path.cwd()
    for root in roots:
        path = Path(root).expanduser()
        if not path.is_absolute():
            raise RoutingError('code roots must be absolute paths or start with ~/')
        if cwd.is_relative_to(path.resolve()):
            return True
    return False


def native_env(label, profile):
    env = os.environ.copy()
    if label != 'primary':
        env['CLAUDE_CONFIG_DIR'] = str(profile)
    return env


def requested_model(args, primary):
    explicit = option_value(args, '--model')
    if explicit:
        # In BB the bare alias is the opt-in picker entry. The concrete Fable
        # IDs do not expose whether they came from a default or an explicit pick.
        return explicit.lower(), explicit == 'fable' and bool(os.environ.get('BB_THREAD_ID'))
    explicit = os.environ.get('ANTHROPIC_MODEL')
    if explicit:
        return explicit.lower(), False
    settings = option_value(args, '--settings')
    sources = [Path.cwd() / '.claude/settings.local.json', Path.cwd() / '.claude/settings.json',
               primary / 'settings.json']
    try:
        documents = [json.loads(settings if settings.lstrip().startswith('{') else Path(settings).read_text())] if settings else []
    except (OSError, ValueError):
        documents = []
    for path in sources:
        try:
            documents.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
    model = next((document['model'] for document in documents
                  if isinstance(document, dict) and isinstance(document.get('model'), str)),
                 os.environ.get('ANTHROPIC_DEFAULT_MODEL') or 'opus').lower()
    return model, 'fable' in model


def set_launch_model(args, model):
    for index in range(len(args) - 1, -1, -1):
        if args[index].startswith('--model='):
            return [*args[:index], f'--model={model}', *args[index + 1:]]
        if args[index] == '--model':
            return [*args[:index + 1], model, *args[index + 2:]]
    return ['--model', model, *args]


def parse_reset(line, now):
    match = RESET.search(line)
    if not match:
        return None
    try:
        zone = ZoneInfo(match['zone']) if match['zone'] else None
        year = datetime.fromtimestamp(now, zone).year
        date = match['date']
        date_format = '%d/%m' if '/' in date else '%b %d'
        clock = match['clock'].lower().replace(' ', '')
        clock_format = ('%I' if clock.endswith(('am', 'pm')) else '%H')
        if ':' in clock:
            clock_format += ':%M'
        if clock.endswith(('am', 'pm')):
            clock_format += '%p'
        reset = datetime.strptime(f'{year} {date} {clock}', f'%Y {date_format} {clock_format}')
        reset = reset.replace(tzinfo=zone)
        if reset.timestamp() < now - 180 * 86400:
            reset = reset.replace(year=year + 1)
        elif reset.timestamp() > now + 180 * 86400:
            reset = reset.replace(year=year - 1)
        return reset.timestamp()
    except (ValueError, ZoneInfoNotFoundError):
        return None


def read_windows(output, model, now):
    limits = {}
    for line in output.splitlines():
        line = re.sub(r'\x1b\[[0-9;]*m', '', line)
        if not line.lstrip().lower().startswith(('current session', 'current week')):
            continue
        row = QUOTA_ROW.match(line)
        if not row:
            raise RoutingError('unrecognized /usage row')
        label = row.group(1).lower()
        if label in limits or not 0 <= float(row.group(2)) <= 100:
            raise RoutingError('invalid or duplicate /usage row')
        limits[label] = (float(row.group(2)), parse_reset(line, now))
    required = {WEEKLY_WINDOW, FABLE_WINDOW} if model == 'fable' else {WEEKLY_WINDOW}
    applicable = required | {SESSION_WINDOW, f'current week ({model})'}
    if any(name not in limits for name in required):
        raise RoutingError('missing quota in /usage')
    return {name: reading for name, reading in limits.items() if name in applicable}


def account_plan(label, profile):
    # Read the account metadata refreshed by Claude itself, without opening its
    # credential store. `auth status` can retain the tier from an older login.
    config = Path.home() / '.claude.json' if label == 'primary' else profile / '.claude.json'
    try:
        data = json.loads(config.read_text())
    except (OSError, ValueError):
        return None
    account = data.get('oauthAccount') if isinstance(data, dict) else None
    if not isinstance(account, dict):
        return None
    organization = account.get('organizationType')
    if organization == 'claude_free':
        return 'free'
    if organization == 'claude_pro':
        return 'pro'
    if organization == 'claude_ultra':
        return 'ultra'
    return {'default_claude_max_5x': 'max', 'default_claude_max_20x': 'ultra',
            'default_claude_pro': 'pro', 'default_claude_free': 'free'}.get(account.get('organizationRateLimitTier'))


def probe_usage(binary, label, profile, model):
    env = native_env(label, profile)
    # Do not set CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC here: it appears to stop
    # /usage from fetching quota, so rows showed only when another run had just done so.
    env.update(LC_ALL='C', LANG='C', NO_COLOR='1', CLAUDE_ROTATE_PROBE='1')
    # A clean cwd and safe mode avoid running project hooks, plugins or MCP servers
    # in a probe. /usage is a local CLI command. Never retry with a model prompt.
    try:
        with tempfile.TemporaryDirectory(prefix='claude-rotate-usage-') as directory:
            probe = subprocess.run([binary, '--safe-mode', '-p', '--no-session-persistence',
                                    '--no-chrome', '--strict-mcp-config', '/usage'],
                                   cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   text=True, errors='replace', timeout=25)
    except subprocess.TimeoutExpired:
        raise RoutingError('/usage timed out') from None
    plan = account_plan(label, profile)
    # Pro can use Fable with paid usage credits; rotation only uses included quota.
    if plan == 'free' or (plan == 'pro' and model == 'fable'):
        return plan, {}
    if plan not in PLAN_SIZE:
        raise RoutingError('unrecognized Claude subscription tier')
    if probe.returncode:
        raise RoutingError('/usage exited unsuccessfully')
    return plan, read_windows(probe.stdout, model, time.time())


FRESH_SECONDS = 300      # Reuse a reading this recent without asking again.
STALE_SECONDS = 6 * 3600  # Oldest reading that may stand in for a failed check.


def reported_resets(profile, checked_at, model):
    """Find rejected quota events recorded by Claude, including BB SDK turns."""
    kinds = {'five_hour', 'seven_day'}
    if model == 'fable':
        kinds.update({'seven_day_fable', 'seven_day_overage_included'})
    elif model in ('opus', 'sonnet'):
        kinds.add(f'seven_day_{model}')
    for path in (profile / 'projects').glob('*/*.jsonl'):
        try:
            if path.stat().st_mtime < checked_at:
                continue
            with path.open('rb') as transcript, mmap.mmap(transcript.fileno(), 0, access=mmap.ACCESS_READ) as rows:
                offset = rows.rfind(b'"quotaLimits"')
                while offset != -1:
                    start = rows.rfind(b'\n', 0, offset) + 1
                    end = rows.find(b'\n', offset)
                    raw = rows[start:end if end != -1 else len(rows)]
                    offset = rows.rfind(b'"quotaLimits"', 0, start)
                    try:
                        row = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if row.get('type') != 'assistant' or row.get('error') != 'rate_limit':
                        continue
                    quota = row.get('quotaLimits') or {}
                    reset = quota.get('resetsAt')
                    if (quota.get('status') != 'rejected' or quota.get('rateLimitType') not in kinds
                            or not isinstance(reset, (int, float))):
                        continue
                    try:
                        observed = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
                    except (KeyError, ValueError):
                        continue
                    if checked_at <= observed < reset:
                        yield reset
        except (OSError, ValueError):
            # Claude may still be opening a transcript or pruning it during a launch.
            continue


def quota_remaining(plan, limits, blocked):
    fable = 100 - limits[FABLE_WINDOW][0] if FABLE_WINDOW in limits else None
    return Allowance(plan, 0 if blocked else 100 - max((used for used, _ in limits.values()), default=100), fable)


def read_usage(binary, label, profile, model):
    """Subscription tier and remaining allowance from native Claude.

    /usage sometimes prints no quota rows for a while. A launch then uses the last
    reading from the past six hours and says so, instead of failing to start.
    """
    state = Path.home() / '.local/state/claude-rotate'
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    saved = state / f'usage-{label}-{model}'
    now = time.time()
    plan = account_plan(label, profile)
    try:
        cached = json.loads(saved.read_text())
        limits, when = cached['limits'], cached['checked_at']
        age = now - when if plan == cached['plan'] else float('inf')
    except (OSError, ValueError, KeyError, TypeError):
        limits, when, age = {}, now, float('inf')
    has_recent_reading = 0 <= age < STALE_SECONDS
    resets = list(reported_resets(profile, when, model)) if has_recent_reading else []
    blocked = any(reset > now for reset in resets)
    expired = any(reset <= now for reset in resets) or any(
        reset is not None and reset <= now for _, reset in limits.values())
    cache_usable = has_recent_reading and not expired
    if cache_usable and age < float(os.environ.get('CLAUDE_ROTATE_FRESH_SECONDS', FRESH_SECONDS)):
        return quota_remaining(plan, limits, blocked)
    try:
        try:
            fresh_plan, fresh = probe_usage(binary, label, profile, model)
        except RoutingError:
            time.sleep(2)
            fresh_plan, fresh = probe_usage(binary, label, profile, model)
    except RoutingError as error:
        if account_plan(label, profile) == plan and (cache_usable or blocked):
            print(f'claude-rotate: {label}: {error}; using the reading from '
                  f'{int(age // 60)} minutes ago', file=sys.stderr)
            return quota_remaining(plan, limits, blocked)
        raise
    with tempfile.NamedTemporaryFile(mode='w', dir=state, delete=False) as temporary:
        json.dump({'plan': fresh_plan, 'limits': fresh, 'checked_at': now}, temporary)
    Path(temporary.name).replace(saved)
    blocked = fresh_plan == plan and any(reset > time.time() for reset in reported_resets(profile, now, model))
    return quota_remaining(fresh_plan, fresh, blocked)


def resume_owner(args, flags, profiles, default):
    if flags.intersection({'--resume', '-r'}):
        value = option_value(args, '--resume', '-r')
        try:
            session = str(UUID(value or ''))
        except ValueError:
            return default, False  # Native name search/picker operates in the selected profile.
        owners = [label for label, profile in profiles.items()
                  if next((profile / 'projects').glob(f'*/{session}.jsonl'), None)]
        if len(owners) > 1:
            raise RoutingError('multiple profiles contain this session; set CLAUDE_CONFIG_DIR explicitly')
        return (owners[0], True) if owners else (default, False)
    if flags.intersection({'--continue', '-c'}):
        # Claude puts this folder's transcripts directly in its encoded project directory.
        project = re.sub(r'[^A-Za-z0-9]', '-', str(Path.cwd()))
        latest = {}
        for label, profile in profiles.items():
            files = (profile / 'projects' / project).glob('*.jsonl')
            latest[label] = max((path.stat().st_mtime_ns for path in files), default=0)
        newest = [label for label, timestamp in latest.items() if timestamp and timestamp == max(latest.values())]
        return (newest[0], True) if len(newest) == 1 else (default, False)
    return None, False


def select_auto(binary, model, profiles, config, *, switch_fable=False, require_reading=False):
    reserve = float(os.environ.get('CLAUDE_ROTATE_PRIMARY_RESERVE', '10'))
    if not 0 <= reserve <= 100:
        raise RoutingError('CLAUDE_ROTATE_PRIMARY_RESERVE must be between 0 and 100')
    readings = {}
    problems = []
    with ThreadPoolExecutor(max_workers=len(profiles)) as pool:
        probes = {label: pool.submit(read_usage, binary, label, profile, model)
                  for label, profile in profiles.items() if profile.is_dir() or label == 'primary'}
        problems.extend(f'{label}: profile does not exist; sign in to it first' for label in profiles if label not in probes)
        for label, probe in probes.items():
            try:
                readings[label] = probe.result()
            except RoutingError as error:
                problems.append(f'{label}: {error}')
    # Convert percentages to a common scale and reserve part of primary's capacity.
    scores = {label: (reading.remaining - (reserve if label == 'primary' else 0)) * PLAN_SIZE.get(reading.plan, 0)
              for label, reading in readings.items()}
    if switch_fable:
        healthy_fable = {label: score for label, score in scores.items() if score > 0
                         and (readings[label].fable_remaining or 0) > FABLE_RESERVE}
        if healthy_fable:
            scores = healthy_fable
        elif any(reading.plan in PLAN_SIZE for reading in readings.values()):
            try:
                label, _ = select_auto(binary, 'opus', profiles, config, require_reading=True)
            except RoutingError as error:
                if max(scores.values(), default=0) <= 0:
                    raise
                print(f'claude-rotate: continuing with Fable because Opus is unavailable ({error})', file=sys.stderr)
            else:
                print('claude-rotate: starting on Opus because included Fable allowance is low or exhausted',
                      file=sys.stderr)
                return label, 'opus'
    if max(scores.values(), default=0) <= 0:
        primary_plan = account_plan('primary', profiles['primary'])
        if (not require_reading and 'primary' not in readings and primary_plan in PLAN_SIZE
                and not (primary_plan == 'pro' and model == 'fable')):
            print('claude-rotate: ' + '; '.join(problems) + '; starting on primary', file=sys.stderr)
            return 'primary', None
        detail = '; '.join(problems)
        raise RoutingError('no eligible allowance remains after the primary reserve; check /usage for reset times'
                           + (f' ({detail})' if detail else ''))
    # A machine can prefer one account (the server prefers second, leaving primary
    # for the Mac) for as long as that account has more than 5% of its own allowance.
    prefer_file = config / 'prefer'
    preferred = prefer_file.read_text().strip() if prefer_file.is_file() else ''
    if preferred and preferred not in profiles:
        raise RoutingError('prefer must name a configured profile')
    if preferred in scores and readings[preferred].remaining > 5 and scores[preferred] > 0:
        label = preferred
    else:
        # Successive equal-capacity serial jobs alternate on this machine, even if
        # Claude has not yet reflected the last launch in /usage.
        state = Path.home() / '.local/state/claude-rotate'
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (state / 'last-account').open('a+', encoding='utf-8') as previous:
            fcntl.flock(previous, fcntl.LOCK_EX)
            previous.seek(0)
            last = previous.read().strip()
            order = list(profiles)
            next_index = order.index(last) + 1 if last in profiles else 1
            order = order[next_index:] + order[:next_index]
            label = max(order, key=lambda name: scores.get(name, float('-inf')))
            previous.seek(0)
            previous.truncate()
            previous.write(label + '\n')
    if problems:
        print('claude-rotate: ' + '; '.join(problems) + f'; starting on {label}', file=sys.stderr)
    return label, None


def configured_profiles():
    profiles = {'primary': Path.home().joinpath('.claude').resolve()}
    for label in ('second', 'third'):
        profile = Path(os.environ.get(f'CLAUDE_ROTATE_{label.upper()}_DIR',
                                      f'~/.claude-{label}')).expanduser().resolve()
        if label == 'second' or profile.is_dir():
            profiles[label] = profile
    if len(set(profiles.values())) != len(profiles):
        raise RoutingError('Claude profiles must have distinct directories')
    return profiles


def main():
    args = sys.argv[1:]
    separator = args.index('--') if '--' in args else len(args)
    routed_args = args[:separator]
    code_only = '--rotate-code' in routed_args
    if code_only:
        routed_args = [arg for arg in routed_args if arg != '--rotate-code']
        args = routed_args + args[separator:]
    binary = Path(os.environ.get('CLAUDE_ROTATE_BIN', '~/.local/bin/claude')).expanduser().resolve()
    if binary == Path(__file__).resolve() or not os.access(binary, os.X_OK):
        raise RoutingError('set CLAUDE_ROTATE_BIN to the executable native Claude CLI')
    if (os.environ.get('CLAUDE_ROTATE_EXEC_PID') == str(os.getpid())
            or os.environ.get('CLAUDE_ROTATE_PROBE') == '1'):
        raise RoutingError('CLAUDE_ROTATE_BIN points back to the launcher')
    os.environ['CLAUDE_ROTATE_EXEC_PID'] = str(os.getpid())
    mode = os.environ.get('CLAUDE_ROTATE_MODE', '')
    if mode not in ('', 'primary', 'second', 'third', 'auto'):
        raise RoutingError('CLAUDE_ROTATE_MODE must be primary, second, third or auto')
    if code_only:
        mode = 'auto'
    flags = {arg.split('=', 1)[0] for arg in routed_args if arg.startswith('-')}
    explicit_auth = any(os.environ.get(key) for key in AUTH_ENV)
    config = Path.home() / '.config/claude-rotate'
    paused = (config / 'paused-for-bb-pool').exists()
    resuming = bool(flags.intersection({'--resume', '-r', '--continue', '-c'}))
    # BB supplies pooled credentials, but existing sessions can still need the
    # native profile directory that holds their transcript.
    pooled_resume = (paused and resuming and os.environ.get('BB_THREAD_ID')
                     and os.environ.get('CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST') == '1'
                     and not os.environ.get('CLAUDE_CONFIG_DIR'))
    # Native global flags can precede `auth logout` or another management command.
    utility = bool(SUBCOMMANDS.intersection(routed_args) or flags & {'--help', '-h', '--version', '-v'})
    usage_command = '/usage' in routed_args and mode in ('', 'primary')
    if utility or usage_command or (explicit_auth and not pooled_resume) or (paused and not resuming):
        os.execv(str(binary), [str(binary), *args])
    profiles = configured_profiles()
    if paused:
        label, _ = resume_owner(routed_args, flags, profiles, 'primary')
        os.execve(str(binary), [str(binary), *args], native_env(label, profiles[label]))
    if mode == 'third' and mode not in profiles:
        raise RoutingError('third profile does not exist; sign in to it first')
    # While this file exists, every new session is chosen by remaining allowance, even
    # when it asks for browser, connector or plugin flags (as every BB thread does).
    # Those features then run with whatever the chosen account has authorized.
    rotate_all = (config / 'rotate-all').exists()
    label, found = resume_owner(routed_args, flags, profiles, mode if mode in profiles else 'primary')
    primary_feature = bool(flags & PRIMARY_FLAGS) or needs_primary_tools(routed_args)
    # A transcript can still be resumed on the profile that owns it.
    if label not in (None, 'primary') and primary_feature and not found and not rotate_all:
        raise RoutingError(f'this session belongs to {label} but the requested feature requires primary')
    if label is None:
        if primary_feature and not rotate_all:
            label = 'primary'
        elif mode in profiles:
            label = mode
        elif rotate_all or mode == 'auto' or tool_values(routed_args, {'--tools'}) == [''] or (
                {'--no-chrome', '--strict-mcp-config'} <= flags or in_code_root()):
            model, switch_fable = requested_model(routed_args, profiles['primary'])
            family = next((family for family in ('fable', 'opus', 'sonnet', 'haiku') if family in model), 'other')
            label, replacement_model = select_auto(binary, family, profiles, config, switch_fable=switch_fable)
            if replacement_model:
                args = set_launch_model(routed_args, replacement_model) + args[len(routed_args):]
        else:
            label = 'primary'
    if label != 'primary' and not profiles[label].is_dir():
        raise RoutingError(f'{label} profile does not exist; sign in to it first')
    if sys.stderr.isatty():
        print(f'claude-rotate: {label}', file=sys.stderr)
    os.execve(str(binary), [str(binary), *args], native_env(label, profiles[label]))


if __name__ == '__main__':
    try:
        main()
    except (RoutingError, OSError, ValueError) as error:
        print(f'claude-rotate: {error}', file=sys.stderr)
        sys.exit(2)
