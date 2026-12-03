import json
import os
import pathlib
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows"


def script(workflow, step):
    text = (WORKFLOWS / (workflow + ".yml")).read_text()
    block = text.split("      - name: " + step + "\n", 1)[1].split("\n      - name: ", 1)[0]
    lines = block.split("        run: |\n", 1)[1].splitlines()
    return textwrap.dedent("\n".join(line for line in lines if line.startswith("          ") or not line))


class WorkflowCoordination(unittest.TestCase):
    def run_step(self, workflow, step, env, relation="ahead"):
        with tempfile.TemporaryDirectory() as directory:
            d = pathlib.Path(directory)
            functions = """#!/usr/bin/env bash
if [[ "$*" == *'/git/ref/heads/main'* ]]; then printf '%s\n' "$LATEST_TEST"; else printf '%s\n' "$RELATION_TEST"; fi
"""
            (d / "gh").write_text(functions)
            (d / "sleep").write_text("#!/bin/sh\nexit 0\n")
            (d / "curl").write_text('#!/bin/sh\nprintf \'{"inputCommit":"%s"}\\n\' "$LIVE_TEST"\n')
            for p in d.iterdir():
                p.chmod(0o700)
            output = d / "output"
            output.touch()
            result = subprocess.run(
                ["bash", "-c", script(workflow, step)], cwd=d, text=True, capture_output=True,
                env={**os.environ, **env, "PATH": f"{d}:{os.environ['PATH']}",
                     "GITHUB_REPOSITORY": "test/repo", "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1",
                     "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(d / "summary"),
                     "RELATION_TEST": relation},
            )
            return result, output.read_text()

    def test_two_requests_select_the_same_immutable_newest_input(self):
        latest = "b" * 40
        for requested in ("a" * 40, latest):
            result, output = self.run_step("rebuild-indexes", "Resolve newest queued input",
                                           {"LATEST_TEST": latest, "REQUESTED_SHA": requested})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.strip(), "target_sha=" + latest)
        result, output = self.run_step("rebuild-indexes", "Resolve newest queued input",
                                       {"LATEST_TEST": latest, "REQUESTED_SHA": "a" * 40}, "diverged")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(output, "")

    def test_funnel_noop_preserves_existing_timestamp_and_does_not_trigger_deploy(self):
        from Scripts.update_contribution_funnel import write_if_changed
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "funnel.json"
            first = {"schemaVersion": 1, "generatedAt": "first", "totals": {"ingested": 3}}
            self.assertTrue(write_if_changed(output, first))
            self.assertFalse(write_if_changed(output, {**first, "generatedAt": "second"}))
            self.assertEqual(json.loads(output.read_text()), first)
            self.assertTrue(write_if_changed(output, {**first, "totals": {"ingested": 4}}))
        workflow = (WORKFLOWS / "update-contribution-funnel.yml").read_text()
        self.assertIn("if: steps.commit.outputs.committed == 'true'", workflow)

    def test_older_snapshot_cannot_replace_newer_production(self):
        base = {"CANDIDATE_INPUT": "a" * 40, "LIVE_TEST": "b" * 40}
        step = "Refuse to deploy behind the live data snapshot"
        result, _ = self.run_step("deploy", step, base, "behind")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DEPLOY_SUPERSEDED", result.stderr)
        result, _ = self.run_step("deploy", step, base, "ahead")
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
