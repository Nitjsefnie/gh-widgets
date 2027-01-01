"""Offline popularity acquisition, classification, ranking and SVG tests."""
import contextlib
import importlib.util
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from pathlib import Path
from email.message import Message
from unittest import mock
from tests import _ghw_temp

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('popularity', ROOT / 'src/render-popularity.py')
if spec is None or spec.loader is None:
    raise SystemExit('cannot load render-popularity.py')
popularity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(popularity)
USER = {'login': 'Owner', 'id': 42, 'name': 'Owner Name'}


def repo(name='Owner/Repo', **changes):
    result = {'full_name': name, 'visibility': 'public', 'fork': False,
              'archived': False, 'clone_url': f'https://github.com/{name}.git',
              'default_branch': 'trunk', 'stargazers_count': 2, 'forks_count': 3}
    return {**result, **changes}


def response(data, link='', status=200):
    result = mock.MagicMock()
    result.__enter__.return_value = result
    result.status = status
    result.read.return_value = json.dumps(data).encode()
    result.headers = {'Link': link}
    return result


def git_repository(path, *authors, mailmap=None):
    def git(*arguments, data=b''):
        return subprocess.run(['git', '-C', str(path), *arguments], input=data,
                              check=True, capture_output=True).stdout.strip()
    subprocess.run(['git', 'init', '--bare', '--initial-branch=trunk', str(path)], check=True, capture_output=True)
    for key in ('gc.autoDetach', 'maintenance.autoDetach', 'uploadpack.allowFilter'):
        git('config', key, 'false' if 'Detach' in key else 'true')
    entries = b'100644 blob ' + git('hash-object', '-w', '--stdin', data=mailmap) + b'\t.mailmap\n' if mailmap else b''
    tree, parent = git('mktree', data=entries), b''
    for author in authors:
        commit = (b'tree ' + tree + parent + b'\nauthor ' + author.encode('utf-8')
                  + b' <real@example.org> 1 +0000\n'
                  b'committer Fixture <fixture@example.org> 1 +0000\n\nfixture\n')
        parent = b'\nparent ' + git('hash-object', '-t', 'commit', '-w', '--stdin', data=commit)
    if authors:
        git('update-ref', 'refs/heads/trunk', parent.split()[-1].decode())
    return repo(clone_url=path.as_uri())


class Authors(unittest.TestCase):
    def test_real_empty_git_repository_counts_zero(self):
        with _ghw_temp.tempdir() as directory:
            repository = git_repository(Path(directory) / 'empty.git')
            self.assertEqual(popularity.outsider_commits(repository, USER, set()), 0)

    def test_real_nonempty_history_with_missing_default_branch_fails(self):
        with _ghw_temp.tempdir() as directory:
            path = Path(directory) / 'history.git'
            repository = git_repository(path, 'Real Person')
            repository['default_branch'] = 'missing'
            with self.assertRaisesRegex(RuntimeError, 'Owner/Repo'):
                popularity.outsider_commits(repository, USER, set())
            subprocess.run(['git', '-C', str(path), 'symbolic-ref', 'HEAD',
                            'refs/heads/missing'], check=True, capture_output=True)
            with self.assertRaisesRegex(RuntimeError, 'Owner/Repo'):
                popularity.outsider_commits(repository, USER, set())

    def test_real_corrupt_repository_is_not_treated_as_empty(self):
        with _ghw_temp.tempdir() as directory:
            path = Path(directory) / 'corrupt.git'
            repository = git_repository(path, 'Real Person')
            (path / 'refs' / 'heads' / 'trunk').write_bytes(b'1' * 40 + b'\n')
            with self.assertRaisesRegex(RuntimeError, 'Owner/Repo'):
                popularity.outsider_commits(repository, USER, set())

    def test_real_git_unicode_line_separators_are_author_data(self):
        with _ghw_temp.tempdir() as directory:
            for index, author in enumerate(('Real\u2028Person', 'Real\u0085Person')):
                with self.subTest(author=author):
                    repository = git_repository(Path(directory) / f'history{index}.git', author)
                    self.assertEqual(popularity.outsider_commits(repository, USER, set()), 1)

    def test_malformed_git_records_fail_with_repository_context(self):
        for data in (b'no-fields\0', b'name\x1femail\x1fextra\0', b'name\x1femail'):
            def git(command, data=data, **kwargs):
                if 'log' in command:
                    output = data.decode() if kwargs.get('text') else data
                    return subprocess.CompletedProcess(command, 0, output, b'')
                return subprocess.CompletedProcess(command, 0, b'refs', b'')

            with self.subTest(data=data), mock.patch.object(
                    popularity.subprocess, 'run', side_effect=git):
                with self.assertRaisesRegex(RuntimeError, 'Owner/Repo.*malformed'):
                    popularity.outsider_commits(repo(), USER, set())

    def test_exact_exclusions_and_real_outsiders(self):
        emails = popularity.common.our_emails('Owner', 42, ['work@example.org'])
        cases = [
            ('Else', 'OWNER@users.noreply.github.com', False),
            ('Else', '42+Owner@users.noreply.github.com', False),
            ('Else', 'WORK@example.org', False),
            ('Owner', 'someone@example.org', False),
            ('Owner Name', 'someone@example.org', False),
            ('Deploy[BOT]', 'someone@example.org', False),
            ('Deploy', 'deploy[BOT]@example.org', False),
            ('GitHub', 'noreply@github.com', False),
            ('Real Person', 'real@example.org', True),
            ('Owner Namesake', 'not-work@example.org', True),
            ('Other', '142+Owner@users.noreply.github.com', True),
            ('owner', 'other@example.org', True),
        ] + [('Agent', email, False) for email in (
            'noreply@anthropic.com', 'NOREPLY@openai.com', 'noreply@z.ai',
            'noreply@openrouter.ai')]
        for name, email, expected in cases:
            with self.subTest(name=name, email=email):
                self.assertEqual(popularity.is_outsider(name, email, USER, emails), expected)

    def test_real_commits_only_bare_clone_reads_the_working_tree_clones_authors(self):
        mailmap = b'Owner <42+Owner@users.noreply.github.com> <real@example.org>\n'
        with _ghw_temp.tempdir() as directory, _ghw_temp.tempdir() as scratch:
            repository = git_repository(Path(directory) / 'h.git', 'Real', 'Owner', 'Else', mailmap=mailmap)
            old = str(Path(directory) / 'old')  # The blobless working-tree clone this one replaced.
            subprocess.run(['git', 'clone', '--filter=blob:none', '--single-branch', '--',
                            repository['clone_url'], old], check=True, capture_output=True)
            log = subprocess.run(['git', '-C', old, 'log', '-z', '--format=%an%x1f%ae', 'refs/remotes/origin/trunk',
                                  '--'], check=True, capture_output=True).stdout
            with mock.patch.object(tempfile, 'tempdir', scratch), \
                    mock.patch.object(popularity.subprocess, 'run', wraps=subprocess.run) as run, \
                    mock.patch.object(popularity, 'parse_authors', wraps=popularity.parse_authors) as parse:
                self.assertEqual(popularity.outsider_commits(repository, USER, set()), 2)
            self.assertEqual(parse.call_args.args[0], log)
            self.assertEqual(run.call_args_list[0].args[0][:5], ['git', 'clone', '--bare', '--filter=tree:0', '--single-branch'])
            self.assertEqual(run.call_args_list[-1].args[0][3:], ['log', '--no-use-mailmap', '-z', '--format=%an%x1f%ae', 'refs/heads/trunk', '--'])
            self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_git_failures_name_repo_and_clean_temp(self):
        paths = []
        for phase in ('clone', 'log'):
            paths.clear()

            def git(command, phase=phase, **_kwargs):
                if command[1] == 'clone':
                    paths.append(Path(command[-1]))
                if phase in command:
                    raise subprocess.CalledProcessError(128, command, stderr='git failed')
                return subprocess.CompletedProcess(command, 0, '', '')

            with mock.patch.object(popularity.subprocess, 'run', side_effect=git):
                with self.assertRaisesRegex(RuntimeError, 'Owner/Repo'):
                    popularity.outsider_commits(repo(), USER, set())
            self.assertFalse(paths[0].parent.exists())


class Ranking(unittest.TestCase):
    def test_rescale_ties_single_and_zero(self):
        for scores, expected in (
                ([('b/r', 20, 2, 3, 11, 21), ('A/r', 20, 4, 5, 12, 22),
                  ('a/r', 20, 6, 7, 13, 23), ('c/r', 3, 8, 9, 14, 24)],
                 [('A/r', 10.0, 4, 5, 12, 22), ('a/r', 10.0, 6, 7, 13, 23),
                  ('b/r', 10.0, 2, 3, 11, 21), ('c/r', 1.5, 8, 9, 14, 24)]),
                ([('only/r', 3, 1, 0, 2, 4)], [('only/r', 10.0, 1, 0, 2, 4)]),
                ([('b/r', 0, 0, 0, 0, 0), ('a/r', 0, 0, 0, 0, 0)],
                 [('a/r', 0, 0, 0, 0, 0), ('b/r', 0, 0, 0, 0, 0)]),
                ([], [])):
            self.assertEqual(popularity.rank_repositories(scores), expected)

    def test_top_five_cut(self):
        scores = [(f'o/r{i}', i, i, 0, i * 10, i) for i in range(7)]
        self.assertEqual(popularity.rank_repositories(scores), [
            ('o/r6', 10.0, 6, 0, 60, 6), ('o/r5', 50 / 6, 5, 0, 50, 5), ('o/r4', 40 / 6, 4, 0, 40, 4),
            ('o/r3', 5.0, 3, 0, 30, 3), ('o/r2', 20 / 6, 2, 0, 20, 2)])


class Acquisition(unittest.TestCase):
    def test_weighted_score_components_have_independent_inputs(self):
        repositories = [repo('Owner/Stars', stargazers_count=4, forks_count=0),
                        repo('Owner/Forks', stargazers_count=0, forks_count=5),
                        repo('Owner/Outsiders', stargazers_count=0, forks_count=0),
                        repo('Owner/Cloners', stargazers_count=0, forks_count=0),
                        repo('Owner/Visitors', stargazers_count=0, forks_count=0)]

        def fetch(_token, path, **_kwargs):
            if path == '/user':
                return USER, ''
            uniques = 0
            if path == '/repos/Owner/Cloners/traffic/clones':
                uniques = 7
            if path == '/repos/Owner/Visitors/traffic/views':
                uniques = 11
            return {'count': 9999, 'uniques': uniques}, ''

        def outsiders(repository, _user, _emails):
            return 3 if repository['full_name'] == 'Owner/Outsiders' else 0

        with mock.patch.object(popularity, 'rest', side_effect=fetch), \
                mock.patch.object(popularity, 'rest_pages', side_effect=[[], repositories]), \
                mock.patch.object(popularity, 'outsider_commits', side_effect=outsiders):
            _, scores = popularity.fetch_scores('t')
        self.assertEqual(scores, [('Owner/Stars', 200, 4, 0, 0, 0), ('Owner/Forks', 200, 0, 5, 0, 0),
                                  ('Owner/Outsiders', 15, 0, 0, 0, 0), ('Owner/Cloners', 14, 0, 0, 0, 7),
                                  ('Owner/Visitors', 11, 0, 0, 11, 0)])

    def test_fetched_profile_email_excludes_old_git_name_without_replacing_emails(self):
        user = {**USER, 'email': 'Owner@Example.ORG'}
        repository = repo(stargazers_count=0, forks_count=0)
        pages = [response(user), response([]), response([repository]),
                 response({'uniques': 0}), response({'uniques': 0})]
        git = [subprocess.CompletedProcess([], 0, '', ''),
               subprocess.CompletedProcess([], 0, b'refs', b''),
               subprocess.CompletedProcess([], 0,
                                           b'Old Name\x1fowner@example.org\0'
                                           b'Other Name\x1fwork@example.org\0'
                                           b'Past Name\x1f42+Owner@users.noreply.github.com\0', b'')]
        with mock.patch.dict(os.environ,
                             {'GH_WIDGETS_GH_EXTRA_EMAILS':
                              'work@example.org'}), \
                mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=pages), \
                mock.patch.object(popularity.subprocess, 'run', side_effect=git):
            _, scores = popularity.fetch_scores('t')
        self.assertEqual(scores, [('Owner/Repo', 0, 0, 0, 0, 0)])

    def test_owned_and_org_pages_filter_deduplicate_and_score_uniques(self):
        urls = []
        fixtures = {
            '/user': response(USER),
            '/user/memberships/orgs?per_page=100': response(
                [{'role': 'admin', 'state': 'active', 'organization': {'login': 'Org'}}], '<https://api.github.com/org-page2>; rel="next"'),
            '/org-page2': response([{'role': 'admin', 'state': 'active', 'organization': {'login': 'Other'}}]),
            '/user/repos?affiliation=owner&visibility=public&per_page=100': response([
                repo(), repo('Owner/Private', visibility='private'),
                repo('Owner/Fork', fork=True), repo('Owner/Old', archived=True)],
                '<https://api.github.com/repo-page2>; rel="next"'),
            '/repo-page2': response([repo('Owner/Second')]),
            '/orgs/Org/repos?type=public&per_page=100': response([repo('Org/Repo')]),
            '/orgs/Other/repos?type=public&per_page=100': response([repo('Org/Repo')]),
        }

        def fetch(request, **_kwargs):
            url = request.full_url.removeprefix('https://api.github.com')
            urls.append(url)
            if url.endswith('/traffic/clones'):
                return response({'count': 9999, 'uniques': 7, 'clones': []})
            if url.endswith('/traffic/views'):
                return response({'count': 9999, 'uniques': 11, 'views': []})
            return fixtures[url]

        with mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=fetch), \
                mock.patch.object(popularity, 'outsider_commits', return_value=4):
            user, scores = popularity.fetch_scores('t')
        self.assertEqual(user, USER)
        self.assertEqual(scores, [('Owner/Repo', 265, 2, 3, 11, 7), ('Owner/Second', 265, 2, 3, 11, 7),
                                  ('Org/Repo', 265, 2, 3, 11, 7)])
        self.assertIn('/org-page2', urls)
        self.assertIn('/repo-page2', urls)
        self.assertEqual(len([url for url in urls if '/traffic/' in url]), 6)

    def test_pagination_cycle_fails_instead_of_partial_data(self):
        link = '<https://api.github.com/user/orgs?per_page=100>; rel="next"'
        with mock.patch.object(popularity.urllib.request, 'urlopen',
                               return_value=response([{'login': 'Org'}], link)):
            with self.assertRaises(popularity.common.PaginationLimitError):
                popularity.rest_pages('t', '/user/orgs?per_page=100')

    def test_rest_retry_shape_and_nontransient_errors(self):
        for error in (urllib.error.HTTPError('url', 503, 'down', Message(), None), urllib.error.URLError('down'),
                      popularity.http.client.RemoteDisconnected('closed'), TimeoutError('timed out'), ConnectionResetError('reset'), popularity.http.client.BadStatusLine('x'), popularity.http.client.IncompleteRead(b'')):
            with mock.patch.object(popularity.urllib.request, 'urlopen',
                                   side_effect=[error, response(USER)]), \
                    mock.patch.object(popularity.time, 'sleep') as sleep:
                data, _ = popularity.rest('t', '/user')
            self.assertEqual(data, USER)
            sleep.assert_called_once_with(5)
            with mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=error), \
                    mock.patch.object(popularity.time, 'sleep'):
                with self.assertRaises(type(error)):
                    popularity.rest('t', '/user', retries=1)
        for error in (*(urllib.error.HTTPError('url', s, 'denied', Message(), None) for s in (403, 404)), popularity.http.client.InvalidURL('bad')):
            with mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=error) as urlopen, mock.patch.object(popularity.time, 'sleep'):
                with self.assertRaises(type(error)):
                    popularity.rest('t', '/user')
            self.assertEqual(urlopen.call_count, 1)
        for status in (202, 204):
            with mock.patch.object(popularity.urllib.request, 'urlopen',
                                   return_value=response({}, status=status)):
                with self.assertRaises(urllib.error.HTTPError):
                    popularity.rest('t', '/repos/Owner/Repo/traffic/clones')

    def test_unreadable_traffic_fails_loudly_for_both_endpoints(self):
        for endpoint in ('clones', 'views'):
            def fetch(_token, path, endpoint=endpoint, **_kwargs):
                if path == '/user':
                    return USER, ''
                if path.endswith('/traffic/' + endpoint):
                    raise urllib.error.HTTPError('url', 403, 'denied', Message(), None)
                return {'uniques': 2}, ''

            with mock.patch.object(popularity, 'rest', side_effect=fetch), \
                    mock.patch.object(popularity, 'rest_pages', side_effect=[[], [repo()]]), \
                    mock.patch.object(popularity, 'outsider_commits', return_value=0):
                with self.assertRaisesRegex(RuntimeError, f'Owner/Repo.*{endpoint}'):
                    popularity.fetch_scores('t')

    def test_rate_limited_traffic_error_carries_body_and_headers(self):
        headers = Message()
        headers['retry-after'] = '60'
        headers['x-ratelimit-remaining'] = '0'
        error = urllib.error.HTTPError(
            'url', 403, 'Forbidden', headers,
            io.BytesIO(b'{"message":"You have exceeded a secondary rate limit"}'))
        with mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=error):
            with self.assertRaises(RuntimeError) as caught:
                popularity.score_repository('t', {'full_name': 'o/r'}, {}, set())
        message = str(caught.exception)
        self.assertIn('unreadable traffic/clones', message)
        self.assertIn('{"message":"You have exceeded a secondary rate limit"}', message)
        self.assertIn('retry-after: 60', message)
        self.assertIn('x-ratelimit-remaining: 0', message)


class Overlap(unittest.TestCase):
    def test_two_repositories_acquire_concurrently(self):
        fixtures = {
            '/user': response(USER),
            '/user/memberships/orgs?per_page=100': response([]),
            '/user/repos?affiliation=owner&visibility=public&per_page=100': response(
                [repo('Owner/A'), repo('Owner/B')]),
        }
        barrier = threading.Barrier(2, timeout=10)
        traffic = []
        lock = threading.Lock()

        def fetch(request, **_kwargs):
            url = request.full_url.removeprefix('https://api.github.com')
            if url not in fixtures:
                with lock:
                    traffic.append(url)
                barrier.wait()
                return response({'count': 9999, 'uniques': 5})
            return fixtures[url]

        with mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=fetch), \
                mock.patch.object(popularity, 'outsider_commits', return_value=4):
            _, scores = popularity.fetch_scores('t')
        self.assertEqual(scores, [('Owner/A', 255, 2, 3, 5, 5), ('Owner/B', 255, 2, 3, 5, 5)])
        self.assertEqual(sorted(traffic), [
            '/repos/Owner/A/traffic/clones', '/repos/Owner/A/traffic/views',
            '/repos/Owner/B/traffic/clones', '/repos/Owner/B/traffic/views'])

    def test_one_clone_and_two_traffic_reads_per_repository(self):
        fixtures = {
            '/user': response(USER),
            '/user/memberships/orgs?per_page=100': response([]),
            '/user/repos?affiliation=owner&visibility=public&per_page=100': response(
                [repo('Owner/A'), repo('Owner/B'), repo('Owner/C')]),
        }
        traffic, clones = [], []
        lock = threading.Lock()

        def fetch(request, **_kwargs):
            url = request.full_url.removeprefix('https://api.github.com')
            if url not in fixtures:
                with lock:
                    traffic.append(url)
                return response({'count': 9999, 'uniques': 5})
            return fixtures[url]

        def git(command, **_kwargs):
            if command[1] == 'clone':
                with lock:
                    clones.append(command[-1])
                return subprocess.CompletedProcess(command, 0, '', '')
            if command[3] == 'show-ref':
                return subprocess.CompletedProcess(command, 0, b'refs', b'')
            return subprocess.CompletedProcess(command, 0, b'Real\x1freal@example.org\0', b'')

        recorder = popularity.common.TimingRecorder()
        with mock.patch.object(popularity.common, 'DEBUG_TIMING', True), \
                mock.patch.object(popularity.common, 'timing', recorder), \
                mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=fetch), \
                mock.patch.object(popularity.subprocess, 'run', side_effect=git):
            _, scores = popularity.fetch_scores('t')
        self.assertEqual(scores, [('Owner/A', 240, 2, 3, 5, 5), ('Owner/B', 240, 2, 3, 5, 5),
                                  ('Owner/C', 240, 2, 3, 5, 5)])
        self.assertEqual(len(clones), 3)
        self.assertEqual(len(traffic), 6)
        self.assertEqual(recorder.totals[('process', 'git')][0], 9)

    def test_failed_traffic_leaves_no_temporary_clones(self):
        fixtures = {
            '/user': response(USER),
            '/user/memberships/orgs?per_page=100': response([]),
            '/user/repos?affiliation=owner&visibility=public&per_page=100': response(
                [repo('Owner/A'), repo('Owner/B')]),
        }
        denied = urllib.error.HTTPError('url', 403, 'denied', Message(), None)
        parents = []
        lock = threading.Lock()

        def fetch(request, **_kwargs):
            url = request.full_url.removeprefix('https://api.github.com')
            if url not in fixtures:
                if url == '/repos/Owner/A/traffic/clones':
                    raise denied
                return response({'count': 9999, 'uniques': 5})
            return fixtures[url]

        def git(command, **_kwargs):
            if command[1] == 'clone':
                with lock:
                    parents.append(Path(command[-1]).parent)
                return subprocess.CompletedProcess(command, 0, '', '')
            if command[3] == 'show-ref':
                return subprocess.CompletedProcess(command, 0, b'refs', b'')
            return subprocess.CompletedProcess(command, 0, b'Real\x1freal@example.org\0', b'')

        with _ghw_temp.tempdir() as scratch, mock.patch.object(tempfile, 'tempdir', scratch), \
                mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=fetch), \
                mock.patch.object(popularity.subprocess, 'run', side_effect=git):
            with self.assertRaisesRegex(RuntimeError, 'Owner/A.*traffic/clones'):
                popularity.fetch_scores('t')
            self.assertEqual([parent.parent for parent in parents], [Path(scratch)])
            self.assertEqual(list(Path(scratch).iterdir()), [])


class CardAndCLI(unittest.TestCase):
    def test_full_render_pins_rows_chrome_and_accessibility(self):
        svg = popularity.render_popularity(popularity.THEMES['tokyonight'], USER,
                                           [('Owner/Repo', 100, 2400, 12, 5600, 445),
                                            ('Org/Other', 25, 0, 1200000, 0, 3400)])
        root = ET.fromstring(svg)
        self.assertEqual(root.attrib['viewBox'], '0 0 520 159')
        self.assertEqual(root.attrib['role'], 'img')
        self.assertEqual(root.attrib['aria-labelledby'], 'popularity-title popularity-desc')
        self.assertEqual(root.findtext('{*}title'), 'Repository popularity for Owner')
        self.assertEqual(root.findtext('{*}desc'),
                         'Top repositories for Owner. Owner/Repo: 10.00; Org/Other: 2.50. '
                         'Scores relative to the leader; traffic covers the last 14 days.')
        self.assertEqual([(node.attrib['x'], node.attrib['y'], node.text)
                          for node in root.findall('{*}text')], [
                              ('20', '34', 'repo popularity'),
                              ('20', '52', 'popularity of my public repositories'),
                              ('20', '88', 'repo'), ('285', '88', 'stars'), ('330', '88', 'views'),
                              ('382', '88', 'cloners'), ('425', '88', 'forks'), ('500', '88', 'popularity'),
                              ('20', '105', 'Owner/Repo'), ('285', '105', '2.40k'),
                              ('330', '105', '5.60k'), ('382', '105', '445'),
                              ('425', '105', '12'), ('500', '105', '10.0'),
                              ('20', '127', 'Org/Other'), ('285', '127', '0'), ('330', '127', '0'),
                              ('382', '127', '3.40k'), ('425', '127', '1.20M'), ('500', '127', '2.50')])
        texts = root.findall('{*}text')
        self.assertEqual({key: texts[0].get(key) for key in ('fill', 'font-size', 'font-weight')},
                         {'fill': '#e0af68', 'font-size': '14', 'font-weight': '600'})
        self.assertEqual(texts[1].get('font-size'), '11')
        self.assertEqual(texts[1].get('fill'), '#7a82a2')
        self.assertTrue(all(node.get('font-size') == '10' for node in texts[2:8]))
        for node in (texts[4], texts[10], texts[16]):
            self.assertEqual(node.get('x'), '330')
            self.assertEqual(node.get('fill'), '#7a82a2')
        for node in (texts[13], texts[19]):
            self.assertEqual(node.get('font-weight'), '500')
            self.assertEqual(node.get('font-size'), '11')
        bars = [node.attrib for node in root.findall('{*}rect') if node.get('height') == '3']
        self.assertEqual(bars, [
            {'x': '20', 'y': '110', 'width': '480', 'height': '3', 'rx': '1.5',
             'fill': '#2a2e42', 'fill-opacity': '0.35'},
            {'x': '20', 'y': '110', 'width': '480.0', 'height': '3', 'rx': '1.5', 'fill': '#9ece6a'},
            {'x': '20', 'y': '132', 'width': '480', 'height': '3', 'rx': '1.5',
             'fill': '#2a2e42', 'fill-opacity': '0.35'},
            {'x': '20', 'y': '132', 'width': '120.0', 'height': '3', 'rx': '1.5', 'fill': '#9ece6a'}])

    def test_themes_empty_and_escaping(self):
        for colors in popularity.THEMES.values():
            svg = popularity.render_popularity(colors, USER, [])
            root = ET.fromstring(svg)
            self.assertEqual(root.get('height'), '131')
            self.assertEqual(root.findall('{*}text')[-1].text, 'no public repositories')
            self.assertIn(colors['bg'], svg)
        svg = popularity.render_popularity(popularity.THEMES['tokyonight'],
                                           {**USER, 'login': '<&'}, [('o/<' + 'x' * 90, 1, 0, 0, 0, 0)])
        ET.fromstring(svg)
        self.assertIn('&lt;&amp;', svg)
        self.assertIn('o/&lt;' + 'x' * 30 + '…', svg)

    def test_main_writes_fresh_and_preserves_previous_on_failure(self):
        with _ghw_temp.tempdir() as directory:
            argv = ['render-popularity.py', '--token', 't', '--out-dir', directory]
            output = Path(directory) / 'popularity.svg'
            pages = [response(USER), response([]), response([repo()]),
                     response({'count': 999, 'uniques': 7}),
                     response({'count': 999, 'uniques': 11})]
            git = [subprocess.CompletedProcess([], 0, '', ''),
                   subprocess.CompletedProcess([], 0, b'refs', b''),
                   subprocess.CompletedProcess([], 0, b'Real\x1freal@example.org\0', b'')]
            with mock.patch.object(sys, 'argv', argv), mock.patch.object(
                    popularity.urllib.request, 'urlopen', side_effect=pages), \
                    mock.patch.object(popularity.subprocess, 'run', side_effect=git):
                popularity.main()
            previous = output.read_bytes()
            self.assertIn(b'10.00', previous)
            self.assertIn(b'<text x="330" y="105" text-anchor="end" fill="#7a82a2" '
                          b'font-size="11">11</text>', previous)
            denied = urllib.error.HTTPError('url', 403, 'denied', Message(), None)
            with mock.patch.object(sys, 'argv', argv), mock.patch.object(
                    popularity.urllib.request, 'urlopen', side_effect=[
                        response(USER), response([]), response([repo()]), denied]):
                with self.assertRaisesRegex(RuntimeError, 'Owner/Repo.*traffic/clones'):
                    popularity.main()
            self.assertEqual(output.read_bytes(), previous)
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), ['popularity-narrow.svg', 'popularity.svg'])

    def test_token_file_env_and_cli_override(self):
        with _ghw_temp.tempdir() as directory:
            token_file = Path(directory) / 'token'
            token_file.write_text('from-file\n', encoding='utf-8')
            env = {'GH_WIDGETS_GH_TOKEN_FILE': str(token_file),
                   'GH_WIDGETS_OUT_DIR': directory, 'GH_WIDGETS_THEME': 'gruvbox'}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(sys, 'argv', ['render-popularity.py']):
                args, token = popularity.parse_args()
            self.assertEqual((args.out_dir, args.theme, token), (directory, 'gruvbox', 'from-file'))
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                    sys, 'argv', ['render-popularity.py', '--token', 'cli', '--theme', 'catppuccin']):
                args, token = popularity.parse_args()
            self.assertEqual((args.theme, token), ('catppuccin', 'cli'))
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, 'argv', ['render-popularity.py']), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                popularity.parse_args()

    def test_argparse_defaults_read_the_env_name(self):
        for attr, name, bare, prefixed in (('token_file', 'GH_TOKEN_FILE', '/bare/t', '/prefixed/t'),
                                           ('out_dir', 'OUT_DIR', '/bare/out', '/prefixed/out'),
                                           ('theme', 'THEME', 'gruvbox', 'github-dark')):
            for env, expected in (({name: bare}, bare), ({name: bare, 'GH_WIDGETS_' + name: prefixed}, prefixed)):
                with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.object(sys, 'argv', ['render-popularity.py', '--token', 't']):
                    self.assertEqual(getattr(popularity.parse_args()[0], attr), expected)

    def test_help_from_other_directory(self):
        with _ghw_temp.tempdir() as directory:
            proc = subprocess.run([sys.executable, str(ROOT / 'src/render-popularity.py'), '--help'],
                                  cwd=directory, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('--token-file', proc.stdout)
        self.assertNotIn('--resync', proc.stdout)
        self.assertNotIn('--cache-file', proc.stdout)

    def test_a_failed_run_prints_one_line_and_exits_like_the_other_renderers(self):
        refused = urllib.error.HTTPError('url', 401, 'Unauthorized', Message(), io.BytesIO(b'Bad credentials'))
        self.addCleanup(refused.close)
        for error, env, code, line in (
                (refused, {'GH_TOKEN': 't'}, 1, 'HTTP 401: Bad credentials\n'),
                (urllib.error.URLError('no route'), {'GH_TOKEN': 't'}, 2, 'error: <urlopen error no route>\n'),
                (None, {'GH_WIDGETS_GH_TOKEN_FILE': 'absent'}, 2, "error: [Errno 2] No such file or directory: 'absent'\n")):
            with self.subTest(line=line), mock.patch.object(sys, 'argv', ['render-popularity.py']), \
                    mock.patch.dict(os.environ, env, clear=True), mock.patch.object(popularity.time, 'sleep'), \
                    mock.patch.object(popularity.urllib.request, 'urlopen', side_effect=error), \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
                runpy.run_path(str(ROOT / 'src/render-popularity.py'), run_name='__main__')
            self.assertEqual((caught.exception.code, stderr.getvalue()), (code, line))


if __name__ == '__main__':
    unittest.main()
