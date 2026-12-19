"""Reports score with the live fine-tuned model, refuse training repos, record spend (HOK-3722)."""

from __future__ import annotations

import gzip
import json

import pytest

from src.arbiter import jev_state as js
from src.arbiter import rework_report_scoring as rrs
from src.arbiter import rework_scoring
from src.arbiter.rework_consent import CURRENT_DISCLOSURE_VERSION
from src.arbiter.rework_live import fine_tuned as ft
from src.arbiter.rework_live import scorer
from src.arbiter.rework_model import repo_digest
from tests.unit.arbiter.rework_live.test_fine_tuned import (  # noqa: F401 - fixtures
    AS_OF,
    CharTokenizer,
    Client,
    answer,
    no_sdk,
    pr,
    seeds,
)

REPO = "octo/hello"
VERSION = "rework-risk/0.3.0"
TITLE, BODY = "Private words", "More private words"


def manifest(tmp_path, trained=()):
    path = tmp_path / "rework-risk-0.3.0.json"
    path.write_text(
        json.dumps(
            {
                "format": ft.MANIFEST_FORMAT,
                "model_version": VERSION,
                "base_model": "thinkingmachines/Inkling-2-Mini",
                "samplers": {"0": "a", "1": "b", "2": "c"},
                "threshold": 0.041633065809281465,
                "training_repositories": sorted(repo_digest(r) for r in trained),
            }
        )
    )
    return path


def loader(clients):
    """Load the manifest as the API does, with a character tokenizer and fake seeds."""

    def load(path, sha):
        value = json.loads(path.read_text())
        return ft.FineTunedModel(
            version=value["model_version"],
            threshold=float(value["threshold"]),
            training_repositories=frozenset(value["training_repositories"]),
            file_sha256=sha,
            prompts=ft.PromptBuilder(CharTokenizer()),
            seeds=seeds(clients)[0],
            base_model=value["base_model"],
        )

    return load


@pytest.fixture()
def corpus(tmp_path, monkeypatch, pr):  # noqa: F811 - the imported fixture
    """A one-repo corpus: the PR fixture's two commits as PRs 1 and 2 merged at each."""
    resolved, _, clones = pr
    repo_dir = tmp_path / "corpus" / "octo__hello"
    repo_dir.mkdir(parents=True)
    (repo_dir / "repo.git").symlink_to(clones.path / ".git")
    with gzip.open(repo_dir / "features.jsonl.gz", "wt") as stream:
        for number, base in ((1, clones.base), (2, None)):
            stream.write(
                json.dumps(
                    {
                        "repo": REPO,
                        "pr_number": number,
                        "merge_sha": resolved.head_sha,
                        "base_sha": base,
                        "as_of": "2026-01-10T00:00:00Z",
                        "manifest_version": "rr-merge-features/1.0.0",
                        "features": {},
                    }
                )
                + "\n"
            )
    monkeypatch.setattr(js, "read_evidence", lambda *a: {"title": TITLE, "body": BODY})
    return tmp_path / "corpus"


def options(tmp_path, corpus, model, **extra):
    return {
        "repo": REPO,
        "visibility": "public",
        "consent": None,
        "corpus": corpus,
        "model": model,
        "start": "2026-01-01",
        "end": "2026-02-01",
        "cache_dir": tmp_path / "cache",
        "out": tmp_path / "scores.json",
        "cap_usd": 1.0,
        **extra,
    }


def test_a_report_score_equals_the_live_score_for_the_same_commit(tmp_path, corpus, pr):  # noqa: F811
    clients = [Client(answer(-3.1)), Client(answer(-3.2)), Client(answer(-3.3))]
    model = manifest(tmp_path)
    assert rrs.score_repository_fine_tuned(**options(tmp_path, corpus, model), load=loader(clients))
    report = json.loads((tmp_path / "scores.json").read_text())
    [row] = report["rows"]

    resolved, evidence, clones = pr
    served = loader([Client(answer(-3.1)), Client(answer(-3.2)), Client(answer(-3.3))])(
        model, "f" * 64
    )
    live = scorer.score_revision(resolved, evidence, as_of=AS_OF, clones=clones, model=served)
    # HOK-3719's tolerance is 0.02 log-odds; the same prompt through the same code is exact.
    assert row["prompt_sha256"] == live.result["prompt_sha256"]
    assert row["probability"] == live.result["probability"]
    assert report["header"]["model"]["model_version"] == live.result["model_version"] == VERSION


def test_the_header_names_the_model_and_its_threshold_and_no_reader(tmp_path, corpus):
    clients = [Client(answer(-3.0))] * 3
    rrs.score_repository_fine_tuned(
        **options(tmp_path, corpus, manifest(tmp_path)), load=loader(clients)
    )
    scores = json.loads((tmp_path / "scores.json").read_text())
    header, [row] = scores["header"], scores["rows"]
    model = header["model"]
    assert header["schema_version"] == "rework_risk_scores/1.2.0"
    assert model["reader"] is None
    assert model["base_model"] == "thinkingmachines/Inkling-2-Mini"
    assert model["threshold"]["probability"] == pytest.approx(0.0416, abs=1e-4)
    assert model["threshold"]["probability"] != 0.0508
    assert model["training_rows_merged_before"] < model["target"]["label_as_of"]
    assert header["training_overlap"] == {"checked": True, "in_training": False}
    assert header["not_scored"] == {"no_base_sha": 1}
    assert row["flagged"] == (row["probability"] >= model["threshold"]["probability"])
    spend = header["spend"]
    assert spend["pricing"] == "list" and spend["rows_scored"] == 1
    assert spend["window_usd"] == pytest.approx(spend["usd_per_pr"])
    assert spend["window_usd"] > 0
    assert TITLE not in json.dumps(scores)


def test_a_repo_the_model_trained_on_is_refused_before_anything_is_read(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A training repo must be refused before its corpus is read")

    monkeypatch.setattr(rrs, "_window_rows", unexpected)
    model = manifest(tmp_path, trained=["Octo/Hello"])
    with pytest.raises(rrs.TrainingOverlapError, match="used in training"):
        rrs.score_repository_fine_tuned(
            **options(tmp_path, tmp_path, model), load=loader([Client(answer(0))] * 3)
        )
    assert not (tmp_path / "scores.json").exists()


def test_the_overlap_check_names_only_repos_the_model_never_trained_on(tmp_path):
    model = manifest(tmp_path, trained=["a/trained", "b/trained"])
    result = rrs.trained_on(model, ["a/trained", "c/unseen", "B/Trained", "d/unseen"])
    assert result["trained_on"] == 2 and result["repos"] == 4
    assert result["not_trained_on"] == ["c/unseen", "d/unseen"]
    assert "trained" not in json.dumps(result["not_trained_on"])
    assert "training_repositories" not in result


def test_an_unknown_model_version_has_no_provenance_and_is_refused(tmp_path):
    path = manifest(tmp_path)
    value = json.loads(path.read_text())
    path.write_text(json.dumps({**value, "model_version": "rework-risk/0.4.0"}))
    with pytest.raises(ValueError, match="provenance"):
        rrs.trained_on(path, [REPO])


def test_the_cap_is_never_passed_and_a_rerun_pays_for_nothing(tmp_path, corpus):
    clients = [Client(answer(-3.0)) for _ in range(3)]
    model = manifest(tmp_path)
    assert not rrs.score_repository_fine_tuned(
        **options(tmp_path, corpus, model, cap_usd=0.0), load=loader(clients)
    )
    first = json.loads((tmp_path / "scores.json").read_text())["header"]
    assert first["unresolved_readings"] == 1 and first["spend"]["actual_usd"] == 0
    assert first["spend"]["reservation_usd_per_row"] > 0
    assert sum(c.calls for c in clients) == 0

    assert rrs.score_repository_fine_tuned(**options(tmp_path, corpus, model), load=loader(clients))
    paid = json.loads((tmp_path / "scores.json").read_text())["header"]["spend"]
    assert sum(c.calls for c in clients) == 3 and paid["actual_usd"] > 0

    assert rrs.score_repository_fine_tuned(**options(tmp_path, corpus, model), load=loader(clients))
    again = json.loads((tmp_path / "scores.json").read_text())["header"]["spend"]
    assert sum(c.calls for c in clients) == 3
    assert again["actual_usd"] == 0 and again["window_usd"] == paid["window_usd"]


def test_a_missing_seed_fails_and_keeps_nothing_half_scored(tmp_path, corpus):
    clients = [Client(answer(-3.0)), Client(answer(-3.0)), Client(answer(float("nan")))]
    with pytest.raises(ValueError, match="same cache"):
        rrs.score_repository_fine_tuned(
            **options(tmp_path, corpus, manifest(tmp_path)), load=loader(clients)
        )
    assert not (tmp_path / "scores.json").exists()


def consent_file(tmp_path, **change):
    path = tmp_path / "consent.json"
    record = {
        "who": "admin",
        "repo": REPO,
        "when": "2026-12-19T00:00:00Z",
        "disclosure_version": CURRENT_DISCLOSURE_VERSION,
        **change,
    }
    path.write_text(json.dumps(record))
    return path


def test_a_private_repo_records_the_disclosure_it_ran_under(tmp_path, corpus):
    rrs.score_repository_fine_tuned(
        **options(
            tmp_path,
            corpus,
            manifest(tmp_path),
            visibility="private",
            consent=consent_file(tmp_path),
        ),
        load=loader([Client(answer(-3.0))] * 3),
    )
    header = json.loads((tmp_path / "scores.json").read_text())["header"]
    assert header["visibility"] == "private"
    assert header["consent"]["disclosure_version"] == CURRENT_DISCLOSURE_VERSION
    assert "who" not in header["consent"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"disclosure_version": "2026-12-01"}, "disclosure_outdated"),
        ({"repo": "other/repo"}, "repo_mismatch"),
        ({"when": "yesterday"}, "incomplete"),
    ],
)
def test_a_private_repo_without_current_consent_is_refused_before_any_text_is_read(
    tmp_path, monkeypatch, change, reason
):
    def unexpected(*args, **kwargs):
        pytest.fail("Consent must be checked before the model or corpus is touched")

    monkeypatch.setattr(rrs, "_window_rows", unexpected)
    with pytest.raises(ValueError, match=reason):
        rrs.score_repository_fine_tuned(
            **options(
                tmp_path,
                tmp_path,
                tmp_path / "missing.json",
                visibility="private",
                consent=consent_file(tmp_path, **change),
            ),
            load=unexpected,
        )
    with pytest.raises(ValueError, match="requires a consent"):
        rrs.score_repository_fine_tuned(
            **options(tmp_path, tmp_path, tmp_path / "m.json", visibility="private"),
            load=unexpected,
        )


def test_no_private_repo_is_scored_with_0_2_0(tmp_path, monkeypatch):
    monkeypatch.setattr(rework_scoring, "load_model", lambda path: pytest.fail("loaded"))
    with pytest.raises(ValueError, match="fine-tuned"):
        rework_scoring.score_repository(
            **options(
                tmp_path,
                tmp_path,
                tmp_path / "model.joblib",
                visibility="private",
                consent=consent_file(tmp_path),
            )
        )


def test_the_command_chooses_the_scorer_by_the_model_file(tmp_path, monkeypatch, capsys):
    from scripts.arbiter import rework_risk

    called = []
    monkeypatch.setattr(
        rrs, "score_repository_fine_tuned", lambda **kw: called.append("fine") or True
    )
    monkeypatch.setattr(rework_risk, "score_repository", lambda **kw: called.append("0.2.0"))
    base = [
        "score", "--repo", REPO, "--visibility", "public", "--corpus", str(tmp_path),
        "--from", "2026-01-01", "--until", "2026-02-01", "--cache-dir", str(tmp_path),
        "--out", str(tmp_path / "s.json"), "--cap-usd", "1",
    ]  # fmt: skip
    assert rework_risk.main([*base, "--model", str(manifest(tmp_path))]) == 0
    rework_risk.main([*base, "--model", str(tmp_path / "m.joblib")])
    assert called == ["fine", "0.2.0"]

    model = manifest(tmp_path, trained=["a/trained"])
    assert rework_risk.main(["overlap", "--model", str(model), "--repo", "a/trained"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["trained_on"] == 1 and printed["not_trained_on"] == []
