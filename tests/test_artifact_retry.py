"""Every artifact transfer retries: the client throws at once on a network error (actions/upload-artifact#786)."""
import unittest

import yaml

from tests.test_ci_workflows import COMPOSITES, REPO_ROOT, WORKFLOWS

WRAPPERS = {"artifact-upload": "actions/upload-artifact", "artifact-download": "actions/download-artifact"}
NAMELESS = "inputs.name == '' && inputs.pattern == ''"


def artifact_retry_breaks(steps, wrapper=None, inputs=()):
    """Three attempts in a wrapper, 5 s then 10 s apart, or inline where Scorecard publishes and runs nothing."""
    names, breaks = [step.get("uses", "").split("@")[0].lower() for step in steps], []
    publishes = any(name == "ossf/scorecard-action" and step.get("with", {}).get("publish_results") is True for name, step in zip(names, steps))
    for action in sorted(set(names) & set(WRAPPERS.values())):
        at = [index for index, name in enumerate(names) if name == action]
        if action != wrapper and not publishes:
            breaks.append(f"{action} runs outside the {sorted(WRAPPERS)} composites")
        elif len(at) != 3:
            breaks.append(f"{action} makes {len(at)} attempts, not 3")
        for number, index in enumerate(at if len(at) == 3 and (action == wrapper or publishes) else []):
            body, wait = dict(steps[index].get("with", {})), steps[index - 1]
            guard = f"steps.{steps[at[number - 1]].get('id')}.outcome == 'failure'" if number else None
            got = (steps[index].get("if"), steps[index].get("continue-on-error"), body.pop("overwrite", None), body)
            want = (guard, True if number < 2 else None, True if number and action == WRAPPERS["artifact-upload"] else None, {key: f"${{{{ inputs.{key} }}}}" for key in inputs} if wrapper else steps[at[0]].get("with"))
            if got != want:
                breaks.append(f"{action} attempt {number + 1} is {got}, not {want}")
            if wrapper and number and (wait.get("if"), wait.get("run")) != (guard, f"sleep {5 * number}"):
                breaks.append(f"{action} attempt {number + 1} does not wait {5 * number} s first")
    if wrapper == WRAPPERS["artifact-download"] and not (steps and steps[0].get("if") == NAMELESS and steps[0].get("run", "").rstrip().endswith("exit 1")):
        breaks.append(f"the first step does not exit 1 under `if: {NAMELESS}`")
    return breaks


def _units():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job, body in yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"].items():
            yield f"{path.name}: {job}", body.get("steps", []), None, ()
    for path in sorted(COMPOSITES.glob("*/action.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        yield path.parent.name, document["runs"].get("steps", []), WRAPPERS.get(path.parent.name), document.get("inputs", {})


class TestArtifactTransfersRetry(unittest.TestCase):
    def test_every_artifact_transfer_retries_and_passes_its_wrapper_inputs(self):
        breaks, calls = [], 0
        for where, steps, wrapper, forwarded in _units():
            breaks += [f"{where}: {reason}" for reason in artifact_retry_breaks(steps, wrapper, forwarded)]
            for step in (step for step in steps if step.get("uses", "").startswith("$/.github/actions/artifact-")):
                calls, given = calls + 1, set(step.get("with", {}))
                inputs = yaml.safe_load((REPO_ROOT / step["uses"][2:] / "action.yml").read_text(encoding="utf-8"))["inputs"]
                if not {key for key, spec in inputs.items() if spec.get("required")} <= given <= set(inputs):
                    breaks.append(f"{where}: {step.get('name')} passes {sorted(given)}")
        self.assertEqual((calls, breaks), (11, []))

    def test_a_direct_transfer_or_a_broken_retry_is_caught(self):
        units, forwarded = {where: steps for where, steps, *_ in _units()}, {wrapper: inputs for _, _, wrapper, inputs in _units() if wrapper}
        upload, download, scorecard = units["artifact-upload"], units["artifact-download"], units["scorecard.yml: analysis"]
        for steps, wrapper, reason in [
                (units["tests.yml: speed"] + [{"uses": "Actions/Download-Artifact@v0", "with": {"name": "x"}}], None, "runs outside"),
                (scorecard[:4] + scorecard[5:], None, "makes 2 attempts"),
                (upload[:-1] + [{key: value for key, value in upload[-1].items() if key != "if"}], WRAPPERS["artifact-upload"], "attempt 3 is"),
                (upload[:3] + [dict(upload[3], run="sleep 1")] + upload[4:], WRAPPERS["artifact-upload"], "wait 10 s"),
                (download[1:], WRAPPERS["artifact-download"], "exit 1"),
                ([dict(step, **{"with": dict(step["with"], **{"run-id": None})}) if "with" in step else step for step in download], WRAPPERS["artifact-download"], "attempt 1 is")]:
            with self.subTest(reason=reason):
                self.assertIn(reason, " ".join(artifact_retry_breaks(steps, wrapper, forwarded.get(wrapper, ()))))
