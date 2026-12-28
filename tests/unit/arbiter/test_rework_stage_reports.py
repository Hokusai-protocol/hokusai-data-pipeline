import argparse
import gzip
import hashlib
import json
import subprocess
import sys

import pytest

from scripts.arbiter import rework_fetch_reports as fetch
from scripts.arbiter import rework_stage_reports as staging

SNAPSHOT = "hok-3725-" + "a" * 20
COMMITS = ("1" * 40, "2" * 40)
PLAN = {"window": {"merged_from": "2026-04-01", "merged_until": "2026-08-01"}, "as_of": "x"}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Bucket, Key, Body, **_):  # noqa: N803
        self.objects[Key] = Body


@pytest.fixture()
def bench(tmp_path, monkeypatch):
    """A fake SDK and bucket. The SDK writes 300 PRs, or 10 for sample/small."""
    s3, built, commands = FakeS3(), [], []

    def run(command, **_):
        repo, out = command[command.index("--repo") + 1], command[command.index("--out") + 1]
        built.append(repo)
        commands.append(command)
        if repo == "sample/broken":
            return subprocess.CompletedProcess(command, 3, b"", b"no labels")
        owner, name = repo.split("/")
        prs = [{}] * (10 if name == "small" else 300)
        payload = {"schema_version": "arbiter_report/v2", "repo": {"owner": owner, "name": name}}
        body = json.dumps({**payload, "prs": prs}).encode()
        stem = f"{out}/{owner}__{name}"
        with open(f"{stem}.json", "wb") as file:
            file.write(body)
        with open(f"{stem}.summary.json", "w") as file:
            json.dump({"sha256": hashlib.sha256(body).hexdigest(), "prs": len(prs)}, file)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(staging.subprocess, "run", run)
    monkeypatch.setattr(staging, "s3_client", lambda: s3)
    args = argparse.Namespace(
        snapshot=tmp_path / SNAPSHOT,
        work_dir=tmp_path / "work",
        sdk_dir=tmp_path / "sdk",
        bucket="staging",
        attribution_version="2.0.0",
        limit=None,
        jobs=2,
        heap_mb=1024,
        reuse_features=None,
        commands=commands,
    )
    return args, s3, built


def test_a_rerun_reuses_reports_only_from_the_same_sdk(bench):
    args, _, built = bench
    args.limit = 1
    staging.stage(args, PLAN, ["sample/one"], COMMITS[0])
    args.limit = None
    staging.stage(args, PLAN, ["sample/one"], COMMITS[0])
    assert built == ["sample/one"]
    staging.stage(args, PLAN, ["sample/one"], COMMITS[1])
    assert built == ["sample/one", "sample/one"]


def test_manifest_lists_uploads_and_skips(bench):
    args, s3, _ = bench
    repos = ["sample/broken", "sample/one", "sample/small"]
    result = staging.stage(args, PLAN, repos, COMMITS[0])
    assert result["staged"] == 1
    assert result["skipped"] == {"build_failed": 1, "too_few_prs": 1}
    manifest = json.loads(s3.objects[result["manifest"]])
    assert [entry["repo"] for entry in manifest["reports"]] == ["sample/one"]
    assert manifest["sdk_commit"] == COMMITS[0]
    assert manifest["attribution_version"] == "2.0.0"
    assert set(s3.objects) == {manifest["reports"][0]["key"], result["manifest"]}


def test_fetch_accepts_a_staged_batch_and_refuses_a_changed_report(bench, tmp_path, monkeypatch):
    args, s3, _ = bench
    result = staging.stage(args, PLAN, ["sample/one"], COMMITS[0])
    monkeypatch.setattr(fetch, "get", lambda _, key, target: target.write_bytes(s3.objects[key]))
    out = tmp_path / "batch"
    argv = ["fetch", "--bucket", "staging", "--manifest", result["manifest"], "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    fetch.main()
    assert (out / "repos.txt").read_text() == "sample/one\n"
    s3.objects[result["manifest"].replace("manifest", "sample__one")] += b" "
    with pytest.raises(ValueError, match="does not match"):
        fetch.main()


def test_the_sdk_must_be_unedited_and_use_the_named_rule(tmp_path):
    built = tmp_path / "packages/scan/dist/attribution"
    built.mkdir(parents=True)
    (built / "public-agents.js").write_text(
        "export const PUBLIC_AGENT_ATTRIBUTION_VERSION = '1.0.0';"
    )
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603
    subprocess.run([*git, "add", "."], check=True)  # noqa: S603
    subprocess.run([*git, "commit", "-qm", "x"], check=True)  # noqa: S603
    assert len(staging.sdk_commit(tmp_path, "1.0.0")) == 40
    with pytest.raises(ValueError, match="1.0.0, not 2.0.0"):
        staging.sdk_commit(tmp_path, "2.0.0")
    (built / "public-agents.js").write_text("edited")
    with pytest.raises(ValueError, match="local edits"):
        staging.sdk_commit(tmp_path, "1.0.0")


def test_features_are_reused_only_where_an_earlier_report_exists(bench, tmp_path):
    args, _, _ = bench
    args.reuse_features = tmp_path / "earlier"
    args.reuse_features.mkdir()
    (args.reuse_features / "sample__one.json").write_text("{}")
    staging.stage(args, PLAN, ["sample/one", "sample/two"], COMMITS[0])
    reused = {c[c.index("--repo") + 1]: "--reuse-features" in c for c in args.commands}
    assert reused == {"sample/one": True, "sample/two": False}


def test_new_scans_without_any_issue_evidence_are_refused(tmp_path):
    plan = {"repos": [{"repo": "a/old", "imported": True}, {"repo": "a/new", "imported": False}]}

    def scan(name, evidence, reworked):
        folder = tmp_path / "corpus" / name
        folder.mkdir(parents=True, exist_ok=True)
        month = {"30": {"rows": 100, "true": reworked}}
        (folder / "corrective.cr-0.2.0.summary.json").write_text(
            json.dumps({"corrective_by_horizon": month})
        )
        with gzip.open(folder / "candidates.jsonl.gz", "wt") as file:
            file.write(json.dumps({"evidence": [{"kind": evidence}]}) + "\n")

    scan("a__old", "closes_issue_citing_original", 3)
    scan("a__new", "cites_original_pr", 1)
    with pytest.raises(ValueError, match="no fixes through issues"):
        staging.outcome_check(tmp_path, plan)
    scan("a__new", "closes_issue_citing_original", 2)
    assert staging.outcome_check(tmp_path, plan) == {
        "new": {"rework_rate": 0.02, "issue_links": 1},
        "published": {"rework_rate": 0.03, "issue_links": 1},
    }
