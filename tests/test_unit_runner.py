"""Run the deployed unit schedules against stubbed renderers."""
import json
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests import _ghw_temp

ROOT = Path(__file__).resolve().parents[1]
UNITS = ('gh-widgets.service', 'gh-widgets-resync.service')
STEPS = ('lookup', 'profile', 'impact', 'responsiveness', 'stars', 'popularity')
COMMANDS = ('gh', 'render-gh-widgets.py', 'render-impact.py',
            'render-responsiveness.py', 'render-stars.py', 'render-popularity.py')
STUB = '''import json, os, subprocess, sys, time
from pathlib import Path
root = Path(os.environ['GH_WIDGETS_OUT_DIR'])
step = sys.argv[1]
(root / (step + '.start')).write_text(json.dumps({
    'time': time.monotonic(), 'args': sys.argv[2:],
    'orgs': os.environ.get('GH_WIDGETS_GH_EXTRA_ORGS'),
    'cache': os.environ.get('GH_WIDGETS_CACHE_FILE'),
    'python': sys.executable, 'path': os.environ['PATH'].split(os.pathsep)[0]}))
time.sleep(json.loads(os.environ['GH_WIDGETS_STUB_DELAYS']).get(step, 0))
failed = os.environ.get('GH_WIDGETS_STUB_FAIL') == step
if step == 'lookup':
    # Emulate `gh api --jq` over one membership per filter limb: only A and B count.
    print(subprocess.run(['jq', '-r', sys.argv[-1]], check=True, capture_output=True, text=True, input=json.dumps([
        {'role': 'admin', 'state': 'active', 'organization': {'login': 'A'}},
        {'role': 'member', 'state': 'active', 'organization': {'login': 'Member'}},
        {'role': 'admin', 'state': 'pending', 'organization': {'login': 'Pending'}},
        {'role': 'admin', 'state': 'active', 'organization': {'login': 'B'}}])).stdout, end='')
elif not failed:
    (root / (step + '.svg')).write_text(step)
(root / (step + '.end')).write_text(str(time.monotonic()))
sys.exit(7 if failed else 0)
'''


def run_unit(unit, fail='', delays=None, timing='', token_name='prefixed',
             python: str | None = sys.executable):
    # pylint: disable=too-many-locals
    """Relocate deployed command paths only; execute the unit's actual argv."""
    starts = [line.split('=', 1)[1] for line in
              (ROOT / 'units' / unit).read_text(encoding='utf-8').splitlines()
              if line.startswith('ExecStart=')]
    if len(starts) != 1:
        raise AssertionError('the unit must invoke one complete schedule')
    with _ghw_temp.tempdir(prefix='ghwidgets-unit-') as directory:
        root = Path(directory)
        token = root / 'token'
        token.write_text('offline', encoding='utf-8')
        stub = root / 'stub.py'
        stub.write_text(STUB, encoding='utf-8')
        text = (ROOT / 'scripts/run-gh-widgets.sh').read_text(encoding='utf-8')
        # gh is a shell function; each renderer is a stub file run by the selected interpreter.
        functions = [f'fake_lookup() {{ {shlex.quote(sys.executable)} '
                     f'{shlex.quote(str(stub))} lookup "$@"; }}\n']
        text = text.replace('/usr/local/bin/gh', 'fake_lookup')
        for step, command in zip(STEPS[1:], COMMANDS[1:]):
            (root / command).write_text(
                f'import sys\nsys.argv.insert(1, {step!r})\n' + STUB,
                encoding='utf-8')
            text = text.replace('/usr/local/bin/' + command, str(root / command))
        runner = root / 'runner.sh'
        runner.write_text(''.join(functions) + text, encoding='utf-8')
        argv = [str(runner) if arg == '/usr/local/bin/run-gh-widgets.sh' else arg
                for arg in shlex.split(starts[0])]
        # Strip both token names so only the scenario sets them.
        env = {name: value for name, value in os.environ.items()
               if name not in ('GH_TOKEN_FILE', 'GH_WIDGETS_GH_TOKEN_FILE')}
        if token_name == 'prefixed':
            env['GH_WIDGETS_GH_TOKEN_FILE'] = str(token)
        elif token_name == 'bare':
            env['GH_TOKEN_FILE'] = str(token)
        elif token_name == 'both':
            env['GH_TOKEN_FILE'] = str(root / 'bare-token-missing')
            env['GH_WIDGETS_GH_TOKEN_FILE'] = str(token)
        elif token_name == 'empty-prefixed':
            env['GH_TOKEN_FILE'] = str(token)
            env['GH_WIDGETS_GH_TOKEN_FILE'] = ''
        env.pop('GH_WIDGETS_PYTHON', None)
        if python is not None:
            env['GH_WIDGETS_PYTHON'] = python
        env.update({'GH_WIDGETS_OUT_DIR': directory,
                    'GH_WIDGETS_CACHE_FILE': str(root / 'profile-cache.json'),
                    'GH_WIDGETS_DEBUG_TIMING': timing,
                    'GH_WIDGETS_STUB_FAIL': fail,
                    'GH_WIDGETS_STUB_DELAYS': json.dumps(delays or {})})
        # Files, not pipes: communicate() would wait on pipes inherited by children outliving a runner that exits early.
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            start = time.monotonic()
            result = subprocess.run(argv, env=env, stdout=stdout, stderr=stderr,
                                    text=True, check=False, timeout=20)
            elapsed = time.monotonic() - start
            stdout.seek(0)
            stderr.seek(0)
            result.stdout = stdout.read().decode()
            result.stderr = stderr.read().decode()
        files = {p.name: p.read_text(encoding='utf-8') for p in root.iterdir()
                 if p.suffix in ('.start', '.end', '.svg')}
        return result, elapsed, files


@unittest.skipUnless(sys.platform.startswith('linux'),
                     'the deployed units target Linux and use bash EPOCHREALTIME')
class UnitSchedule(unittest.TestCase):
    def test_stubbed_wall_is_longest_chain_plus_two_seconds(self):
        # Chain: 5 * 0.5 = 2.5 s; popularity: 2.5 s. Serial: 5 s > 4.5 s.
        delays = dict.fromkeys(STEPS, 0.5)
        delays['popularity'] = 2.5
        for unit in UNITS:
            with self.subTest(unit=unit):
                result, wall, files = run_unit(unit, delays=delays)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({s for s in STEPS if s + '.end' in files}, set(STEPS))
                self.assertLessEqual(wall, 2.5 + 2)

    def test_dependencies_and_independent_branches_overlap(self):
        for unit in UNITS:
            with self.subTest(unit=unit):
                result, _, files = run_unit(unit, delays=dict.fromkeys(STEPS, 0.1))
                self.assertEqual(result.returncode, 0, result.stderr)
                starts = {s: json.loads(files[s + '.start'])['time'] for s in STEPS}
                ends = {s: float(files[s + '.end']) for s in STEPS}
                for before, after in (('lookup', 'profile'), ('profile', 'impact'),
                                      ('impact', 'responsiveness'),
                                      ('responsiveness', 'stars')):
                    self.assertLessEqual(ends[before], starts[after])
                self.assertLess(starts['popularity'], ends['stars'])
                self.assertLess(starts['lookup'], ends['popularity'])

    def test_failure_skips_dependents_and_waits_for_all_other_cards(self):
        for unit in UNITS:
            for index, failed in enumerate(STEPS):
                with self.subTest(unit=unit, failed=failed):
                    delays = dict.fromkeys(STEPS, 0.02)
                    delays['popularity'] = 0 if failed == 'popularity' else 0.25
                    result, _, files = run_unit(
                        unit, fail=failed, delays=delays)
                    skipped = set(STEPS[index + 1:5]) if index < 5 else set()
                    started = set(STEPS) - skipped
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f'{failed} failed', result.stderr)
                    self.assertEqual({s for s in STEPS if s + '.start' in files}, started)
                    self.assertEqual({s for s in STEPS if s + '.end' in files}, started)
                    self.assertEqual({s for s in STEPS if s + '.svg' in files},
                                     started - {'lookup', failed})
                    for step in skipped:
                        self.assertIn(f'{step} skipped', result.stderr)

    def test_resync_reaches_exactly_profile_and_impact_with_original_paths(self):
        for unit in UNITS:
            with self.subTest(unit=unit):
                result, _, files = run_unit(unit)
                self.assertEqual(result.returncode, 0, result.stderr)
                args = {s: json.loads(files[s + '.start'])['args'] for s in STEPS}
                resync = ['--resync'] if unit == UNITS[1] else []
                self.assertEqual(args, {
                    'lookup': ['api', '--paginate', 'user/memberships/orgs', '--jq',
                               '.[] | select(.role == "admin" and .state == "active") | .organization.login'],
                    'profile': resync, 'impact': resync + [
                        '--cache-file', '/var/lib/gh-widgets/impact-cache.json'],
                    'responsiveness': ['--cache-file', '/var/lib/gh-widgets/impact-cache.json'],
                    'popularity': [],
                    'stars': ['--cache-file', '/var/lib/gh-widgets/stars-cache.json']})
                profile = json.loads(files['profile.start'])
                self.assertEqual(profile['orgs'], 'A,B')
                self.assertTrue(profile['cache'].endswith('/profile-cache.json'))

    def test_the_example_resync_rereads_everything_with_the_hourly_units_settings(self):
        hourly, resync = ((ROOT / 'examples' / unit).read_text(encoding='utf-8').splitlines() for unit in UNITS)
        self.assertEqual([line for line in resync if line.startswith('ExecStart=')], [
            'ExecStart=/usr/local/bin/render-gh-widgets.py --resync',
            'ExecStart=/usr/local/bin/render-impact.py --resync',
            'ExecStart=/usr/local/bin/render-responsiveness.py'])
        self.assertEqual(*([line for line in unit if line.startswith('Environment=')] for unit in (hourly, resync)))

    def test_org_lookup_timing_is_opt_in_and_lookup_failure_propagates(self):
        for unit in UNITS:
            for timing in ('', '1'):
                with self.subTest(unit=unit, timing=timing):
                    result, _, _ = run_unit(unit, timing=timing)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, '')
                    lines = result.stdout.splitlines()
                    self.assertRegex(lines[0], r'^python: \S+ \S+$')
                    if timing:
                        self.assertRegex(lines[1], r'^orgs-lookup: \d+\.\d+s$')
                    self.assertEqual(len(lines), 2 if timing else 1)
                    result, _, files = run_unit(unit, fail='lookup', timing=timing)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('profile.start', files)

    def test_token_file_reads_prefixed_first_and_bare_on_fallback(self):
        # Unset falls back to the bare name, a present-but-empty prefixed name wins.
        # 'both' fails a bare-first reader, 'bare' a prefixed-only one,
        # 'empty-prefixed' a ${VAR:-$DEFAULT} expansion.
        scenarios = (('prefixed', True), ('bare', True), ('both', True),
                     ('empty-prefixed', False))
        for unit in UNITS:
            for token_name, served in scenarios:
                with self.subTest(unit=unit, token=token_name):
                    result, _, files = run_unit(unit, token_name=token_name)
                    if served:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn('profile.start', files)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('lookup failed', result.stderr)
                        self.assertNotIn('profile.start', files)

    def test_every_renderer_runs_on_the_selected_interpreter_and_its_scripts(self):
        with _ghw_temp.tempdir(prefix='ghwidgets-python-') as directory:
            selected = Path(directory) / 'python-selected'
            selected.symlink_to(sys.executable)
            scripts = subprocess.run(
                [str(selected), '-c', 'import sysconfig; print(sysconfig.get_path("scripts"))'],
                capture_output=True, text=True, check=True).stdout.strip()
            for unit in UNITS:
                with self.subTest(unit=unit):
                    result, _, files = run_unit(unit, python=str(selected))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, f'python: {platform.python_version()} {selected}\n')
                    for step in STEPS[1:]:
                        start = json.loads(files[step + '.start'])
                        self.assertEqual((start['python'], start['path']), (str(selected), scripts))
            result, _, files = run_unit(UNITS[0], python=str(Path(directory) / 'missing'))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(files, {})
        unset = subprocess.run(['python3', '-c', 'import sys; print(sys.executable)'],
                               capture_output=True, text=True, check=True).stdout.strip()
        result, _, files = run_unit(UNITS[0], python=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(files['impact.start'])['python'], unset)
