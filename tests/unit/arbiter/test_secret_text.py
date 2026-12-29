"""Secrets in a private repo's text (HOK-3550). Every value here is made up, and joined at run
time so that no scanner takes this file for a leak."""

import json
import time
from dataclasses import replace

import pytest

from src.arbiter import jev_state as js
from src.arbiter import rework_report_scoring as rrs
from src.arbiter.rework_live import scorer
from src.arbiter.secret_text import hide_secrets
from tests.unit.arbiter.rework_live.test_fine_tuned import (  # noqa: F401
    AS_OF,
    Client,
    answer,
    no_sdk,
    pr,
)
from tests.unit.arbiter.test_rework_report_scoring import (  # noqa: F401
    consent_file,
    corpus,
    loader,
    manifest,
    options,
)

A = "a1B2c3D4e5F6g7H8i9J0"
PEM = "PRIVATE " + "KEY-----"
TOKENS = [
    "AKIA" + "ABCDEFGH12345678",
    "ghp_" + A * 2,
    "github_" + "pat_" + A * 2,
    "sk-" + "ant-api03-" + A,
    "sk-" + "proj-" + A,
    "sk_" + "live_" + A,
    "xox" + "b-1234567890-" + A,
    "AIza" + A + "abcdefghij12345",
    "npm_" + A + "abcdefghij123456",
    "eyJ" + A + ".eyJ" + A + "." + A,
]


@pytest.mark.parametrize("token", TOKENS)
def test_a_token_with_a_known_shape_goes_wherever_it_is(token):
    text = hide_secrets(f"+call({token!r})\n see {token}.")
    assert token not in text
    assert text == "+call('[secret]')\n see [secret]."


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ('+  "api_key": "q7w8e9r0t1y2u3"', "q7w8e9r0t1y2u3"),
        ("+const clientSecret = 'q7w8e9r0t1y2u3'", "q7w8e9r0t1y2u3"),
        ("+DB_PASSWORD=hunter2x", "hunter2x"),
        ("+  db_password: hunter2x", "hunter2x"),
        ("-password = 'hunter2'", "hunter2"),
        ("+url = 'postgres://app:pa55word@db:5432/x'", "pa55word"),
    ],
)
def test_a_literal_secret_goes_and_its_name_stays(line, secret):
    assert hide_secrets(line) == line.replace(secret, "[secret]")


def test_a_private_key_goes_even_when_its_end_is_outside_the_diff():
    body = "".join(f"+{A * 3}\n" for _ in range(3))
    whole = f"+x\n+-----BEGIN RSA {PEM}\n{body}+-----END RSA {PEM}\n+y"
    assert hide_secrets(whole) == "+x\n+[secret]\n+y"
    assert A not in hide_secrets(f"+-----BEGIN {PEM}\n{body}")


@pytest.mark.parametrize(
    "line",
    [
        '+token = "access_token"',
        "+password: string",
        '+api_key = os.environ["API_KEY_V2"]',
        "+API_KEY=${API_KEY_V2_PROD}",
        '+secret: "{{ vault.key1234567 }}"',
        "+const token = await getToken(user1234)",
        "+max_tokens = 4096",
        "+tokenizer = load_v2(path)",
        '+tokenAddress = "0x' + "a1" * 20 + '"',
        '+secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:x"',
        "+sha = 0bb5cd2e00d263269466890bc9c216f8501d219b3a259ab752186c838cc300bf",
        "+see https://example.com/a?b=1",
    ],
)
def test_ordinary_code_is_left_alone(line):
    assert hide_secrets(line) == line


@pytest.mark.parametrize(
    "text", ["a" * 400_000, "token_" * 70_000, "-----BEGIN " * 40_000, "x:" * 200_000]
)
def test_a_huge_line_is_read_quickly(text):
    started = time.perf_counter()
    hide_secrets(text)
    assert time.perf_counter() - started < 5


def test_a_secret_is_found_before_the_diff_is_cut():
    key = "ghp_" + A * 2
    files = [js.ChangedFile("a.py", "modified", 2, 0, False)]
    patch = "@@ -1 +1,2 @@\n+" + "x" * 80 + f"\n+k = '{key}'"
    budget = patch.index(key) + 20

    def state(**extra):
        built = js.build_state(
            repo="o/r",
            title=key,
            body=key,
            files=files,
            patches={"a.py": patch},
            diff_budget=budget,
            **extra,
        )
        return json.dumps(built.state)

    assert "ghp_" not in state(private=True)
    assert "ghp_" in state(), "a public repo's text is unchanged, and so is its score"


def test_a_private_report_and_the_live_check_hide_the_same_secret(
    tmp_path,
    corpus,  # noqa: F811 - imported fixtures
    pr,  # noqa: F811
    monkeypatch,
):
    seen = []
    real = js.build_state
    title = "Rotate ghp_" + A * 2
    monkeypatch.setattr(js, "read_evidence", lambda *a: {"title": title, "body": ""})
    monkeypatch.setattr(js, "build_state", lambda **k: seen.append(real(**k)) or seen[-1])
    model = manifest(tmp_path)
    clients = [Client(answer(-3.0))] * 3
    private = {"visibility": "private", "consent": consent_file(tmp_path)}
    rrs.score_repository_fine_tuned(
        **options(tmp_path, corpus, model, **private), load=loader(clients)
    )

    resolved, evidence, clones = pr
    monkeypatch.setattr(scorer.rf, "title_at", lambda *a: title)
    scorer.score_revision(
        replace(resolved, is_private=True),
        evidence,
        as_of=AS_OF,
        clones=clones,
        model=loader(clients)(model, "f" * 64),
    )
    assert [b.state["change"]["title"] for b in seen] == ["Rotate [secret]"] * 2
