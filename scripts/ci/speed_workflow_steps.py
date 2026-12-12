"""Run a workflow step's `run:` body as the job runs it, against a synthetic tree."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


def shell_is_posix() -> bool:
    # Deliberately not `counter.bench_is_runnable()` (RUSAGE_CHILDREN exists):
    # folding the two would widen that guard. Tests assert this is true where
    # bash exists, so it cannot become a skip-everything switch.
    if os.name == "nt":
        # `bash` may be the WSL shim (exits 1, prints UTF-16LE), depending on the image.
        return _bash_works()
    return shutil.which("bash") is not None


def _bash_works() -> bool:
    try:
        done = subprocess.run(["bash", "-c", "exit 0"], capture_output=True,
                              check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


class StepRunner:
    """Turns a named step out of a workflow into a command you can run."""

    def job_env(self):
        lines = self.job_lines()
        start = next(i for i, line in enumerate(lines)
                     if line == "    env:")
        return self._env_map(lines[start + 1:], "      ")

    @staticmethod
    def job_lines():
        lines = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8").splitlines()
        start = lines.index("  speed:")
        end = next((index for index in range(start + 1, len(lines))
                    if re.fullmatch(r"  [A-Za-z0-9_-]+:", lines[index])),
                   len(lines))
        return lines[start:end]

    @classmethod
    def job_text(cls):
        return "\n".join(cls.job_lines()) + "\n"

    def step_text(self, step_name):
        text = self.job_text()
        start = text.index(f"      - name: {step_name}")
        end = text.index("\n      - ", start + 10)
        return text[start:end]

    def step_condition(self, step_name):
        declarations = [line.split(":", 1)[1].strip()
                        for line in self.step_text(step_name).splitlines()
                        if line.startswith("        if:")]
        if len(declarations) > 1:
            raise ValueError(f"{step_name!r} declares more than one if condition")
        return declarations[0] if declarations else None

    def step_run(self, step_name):
        # Executing a body without the step's env and working-directory runs a
        # different command from the one that ships.
        lines = self.job_lines()
        start = lines.index(f"      - name: {step_name}")
        block = []
        for line in lines[start:]:
            if line.startswith("      - ") and line is not lines[start]:
                break
            block.append(line)
        env, working_dir = self._step_env(block)
        run_line = next(i for i, line in enumerate(block)
                        if line.startswith("        run: |"))
        body = []
        for line in block[run_line + 1:]:
            if line.startswith("          "):
                body.append(line[10:])
            elif not line.strip():
                body.append("")
            else:
                break
        return env, working_dir, "\n".join(body) + "\n"

    def env_for(self, declared, root, **extra):
        # GH_WIDGETS_REPO and GH_WIDGETS_REPORTS are `${{ }}` expressions the
        # runner expands; here they are the synthetic tree's paths.
        # The step's `python3` is the suite's own interpreter, as setup-python makes it.
        path = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
        return {**os.environ, "PATH": path,
                **{k: v for k, v in declared.items() if "${{" not in v},
                "GH_WIDGETS_REPO": str(root / "head"),
                "GH_WIDGETS_REPORTS": str(root / "reports"),
                "RUNNER_TEMP": str(root),
                "GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                "GITHUB_OUTPUT": str(root / "output.txt"),
                "GITHUB_ENV": str(root / "env.txt"),
                "GH_WIDGETS_ALLOWED_WORKLOAD_REMOVALS": "",
                **extra}

    @staticmethod
    def bash(block, root, working_dir, env):
        # No working-directory means the workspace, as on GitHub, so removing
        # the key from a step fails the test that executes it.
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", block],
            cwd=root / working_dir if working_dir else root, env=env,
            capture_output=True, text=True, check=False)

    def _step_env(self, block):
        env = dict(self.job_env())
        working_dir = None
        step_env = []
        inside = False
        for line in block:
            # Checked first: an `env:` block may run right up to it, and the
            # loop below breaks out of that block on the first line outside.
            if line.startswith("        working-directory:"):
                working_dir = line.split(":", 1)[1].strip()
                continue
            if line.startswith("        env:"):
                inside = True
                step_env = []
                continue
            if inside and (line.startswith("          ")
                           or line.strip().startswith("#")
                           or not line.strip()):
                step_env.append(line)
                continue
            if inside and line.strip():
                break
        env.update(self._env_map(step_env, "          "))
        return env, working_dir

    @staticmethod
    def _env_map(lines, indent):
        env = {}
        for line in lines:
            text = line.strip()
            if text.startswith("#"):
                continue          # comments may be indented or not
            if not text:
                continue          # a blank line separates prose, not keys
            if not line.startswith(indent) or ":" not in text:
                break
            key, _, value = text.partition(":")
            env[key.strip()] = value.strip().strip("\"'")
        return env
