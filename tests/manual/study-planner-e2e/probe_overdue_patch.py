"""Verify and retain a Fixture patch with real PostgreSQL and Docker."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import mkdtemp
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from assistant_lab.dashboard import render_dashboard
from assistant_lab.idle import run_idle
from assistant_lab.runtime import RuntimeConfig
from test_idle_patch import FixtureModel, PLANNER_CLI, PROFILE, fixture_patch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--evidence-parent", type=Path, required=True)
    args = parser.parse_args()
    runtime = RuntimeConfig(ROOT, {"ASSISTANT_DATABASE_URL": os.environ["ASSISTANT_TEST_DATABASE_URL"]})
    owner = f"{args.owner}-{uuid4().hex[:8]}"
    evidence = Path(mkdtemp(prefix="overdue-fixture-", dir=args.evidence_parent))
    print(f"Evidence directory: {evidence}", flush=True)
    catalog = evidence / "patches"
    config = json.loads(PROFILE.read_text(encoding="utf-8"))
    config["catalog"] = catalog.relative_to(ROOT).as_posix()
    profile = evidence / "idle-profile.json"
    profile.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    original = subprocess.check_output(["git", "show", f"{base}:{PLANNER_CLI}"], cwd=ROOT, encoding="utf-8")
    proposal = fixture_patch(original)

    def worker(factory):
        return run_idle(ROOT, factory, demo=False, max_steps=5, max_calls=3, read_budget=1, secret=None,
                        context_tokens=4096, profile_file=profile, runtime=runtime, owner_id=owner)

    result = worker(lambda: FixtureModel(proposal))
    rows = runtime.store().dashboard(owner)
    (evidence / "dashboard.html").write_text(render_dashboard(rows), encoding="utf-8")
    bundle = catalog / "overdue"
    if result:
        if bundle.exists():
            raise SystemExit("FAIL: a failed attempt published a bundle.")
        raise SystemExit("FAIL: worker rejected the proposal. See dashboard.html.")
    row, = (item for item in rows if item["kind"] == "idle")
    attempt, = row["attempts"]
    if (row["status"], row["attempt"], attempt["base_commit"]) != ("completed", 1, base):
        raise SystemExit("FAIL: PostgreSQL did not record the completed attempt.")
    if [transition["status"] for transition in attempt["transitions"]] != ["running", "completed"]:
        raise SystemExit("FAIL: PostgreSQL did not record the expected transitions.")
    if (bundle / "change.patch").read_bytes() != proposal.encode() or not (bundle / "report.md").is_file():
        raise SystemExit("FAIL: published bundle differs from the verified proposal.")
    log = ROOT / "runs" / f"{attempt['run_id']}.jsonl"
    events = [json.loads(line)["event"] for line in log.read_text(encoding="utf-8").splitlines()]
    for event in ("idle_patch_paths_checked", "idle_patch_tests_passed", "idle_published"):
        if events.count(event) != 1:
            raise SystemExit(f"FAIL: expected one {event} event.")

    def unexpected_model():
        raise AssertionError("A published patch must not trigger another model call.")

    if worker(unexpected_model) or runtime.store().dashboard(owner) != rows:
        raise SystemExit("FAIL: repeat worker changed the project state.")
    print(f"PASS: Fixture patch verified in Docker and recorded in PostgreSQL. Patch: {bundle / 'change.patch'}")


if __name__ == "__main__":
    main()
