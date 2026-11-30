import subprocess


def _git(root, *arguments):
    done = subprocess.run(
        ['git', '-C', str(root), *arguments], check=True,
        capture_output=True, text=True)
    return done.stdout


def _config(repo):
    # Per-repo, not -c/GIT_*; no detached gc outliving the tempdir.
    _git(repo, 'config', 'user.name', 'fixture')
    _git(repo, 'config', 'user.email', 'fixture@example.com')
    _git(repo, 'config', 'commit.gpgsign', 'false')
    _git(repo, 'config', 'gc.autoDetach', 'false')
    _git(repo, 'config', 'maintenance.autoDetach', 'false')
