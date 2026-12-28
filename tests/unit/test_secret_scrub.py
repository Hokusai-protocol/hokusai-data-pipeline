"""Secrets never reach storage, and code around them survives."""

import pytest

from src.arbiter.secret_scrub import is_secret_file, scrub, scrub_value

# Split so that secret scanners do not read this file as a leak.
SECRETS = [
    "AKIA" + "IOSFODNN7EXAMPLE",
    "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
    "github_pat_" + "11ABCDEFG0abcdefghij_klmnop",
    "xoxb-" + "123456789012-abcdefGHIJKL",
    "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "sk-ant-" + "api03-abcdefghijklmnop",
    "AIza" + "SyA1234567890abcdefghijklmnopqrstuv",
    "eyJhbGciOi" + "JIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abc123DEF",
    "k9Jx82hQpLzR4vTnWb7YcD3f",
    "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_known_and_random_looking_secrets_go(secret):
    for line in (f"+const x = '{secret}'", f"see {secret} here", f'-  "k": "{secret}",'):
        assert secret not in scrub(line)


@pytest.mark.parametrize(
    "line,gone",
    [
        ("+password: hunter", "hunter"),
        ('+DB_PASSWORD="correct horse"', "correct horse"),
        ("+api_key = 'abc'", "abc"),
        ("+url = postgres://app:p4ss@db/x", "p4ss"),
        ("+Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
        ("+owner: pat@example.com", "pat@example.com"),
    ],
)
def test_named_secrets_and_emails_go(line, gone):
    assert gone not in scrub(line)


def test_a_private_key_goes_even_cut_short_and_lines_still_match():
    key = "+-----BEGIN RSA PRIVATE KEY-----\n+MIIEpAIBAAKCAQEA\n+abcd1234efgh"
    whole = f"{key}\n+-----END RSA PRIVATE KEY-----\n+after();"
    for text in (key, whole):
        out = scrub(text)
        assert "MIIE" not in out and "abcd1234" not in out
        assert out.count("\n") == text.count("\n")
    assert scrub(whole).endswith("+after();")


@pytest.mark.parametrize(
    "line",
    [
        "+tokens = tokenizer.encode(text)",
        "+const token: string",
        "+import { Button } from '@/components/ui/button'",
        "+src/components/rework-check/enable-controls/index.tsx",
        "+function getUserAccountSettingsFromDatabaseConnection() {",
        "+// ------------------------------------------------",
        "@@ -10,7 +10,9 @@ def scrub(text):",
    ],
)
def test_ordinary_code_stays(line):
    assert scrub(line) == line


def test_scrubbing_twice_changes_nothing_more():
    text = "\n".join(f"+x = '{s}'" for s in SECRETS)
    assert scrub(scrub(text)) == scrub(text)


def test_values_inside_json_are_scrubbed():
    assert SECRETS[0] not in repr(scrub_value({"a": [{"b": SECRETS[0]}], "n": 1}))


@pytest.mark.parametrize(
    "path",
    [".env", "app/.env.production", "deploy/id_rsa", "k/server.pem", "a/secrets.yaml", "x.tfvars"],
)
def test_secret_files_are_known(path):
    assert is_secret_file(path)


@pytest.mark.parametrize("path", ["src/env.ts", "docs/secrets-policy/readme.md", "src/keys.py"])
def test_other_files_are_not(path):
    assert not is_secret_file(path)
