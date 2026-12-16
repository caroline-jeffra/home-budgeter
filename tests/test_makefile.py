"""The Makefile's generated-file targets, run in a temporary directory.

No Docker and no network: the Makefile and the two example files are copied next to each
other and only the file targets are run. The repo's own env files are never read.
"""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FILE_TARGETS = [".env.test", "docker-compose.override.yml"]
COPIED = {".env.example", ".env.test.example", "Makefile"}
HEX64 = re.compile(r"[0-9a-f]{64}")
SENTINEL_PW = "sentinelpassword0123456789abcdef"
SENTINEL_TOKEN = "sentineltoken0123456789abcdef"

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A directory holding only the Makefile and the two example files."""
    for name in COPIED:
        shutil.copy(REPO / name, tmp_path / name)
    return tmp_path


def run_make(cwd: Path, *args: str, path: str | None = None) -> subprocess.CompletedProcess[str]:
    """Runs make with only PATH, HOME and TMPDIR, so nothing leaks in from the outer run."""
    env = {
        "PATH": path or os.environ["PATH"],
        "HOME": str(cwd),
        "TMPDIR": str(cwd),
    }
    return subprocess.run(
        ["make", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def parse(path: Path) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    return {k: v for k, v in pairs if not k.startswith("#")}


def seed_env(work: Path, password: str = SENTINEL_PW, token: str = SENTINEL_TOKEN) -> None:
    example = (work / ".env.example").read_text()
    text = example.replace(":POSTGRES_PASSWORD@", f":{password}@")
    text = text.replace("\nPOSTGRES_PASSWORD=", f"\nPOSTGRES_PASSWORD={password}")
    text = text.replace("\nAPI_TOKEN=", f"\nAPI_TOKEN={token}")
    (work / ".env").write_text(text)


def test_generates_all_three_files(work: Path) -> None:
    result = run_make(work, *FILE_TARGETS)

    assert result.returncode == 0, output(result)
    env = parse(work / ".env")
    password, token = env["POSTGRES_PASSWORD"], env["API_TOKEN"]
    assert HEX64.fullmatch(password)
    assert HEX64.fullmatch(token)
    assert password != token
    assert env["DATABASE_URL"] == f"postgresql+psycopg://budget:{password}@localhost:5432/budget"

    test_env = parse(work / ".env.test")
    assert test_env == {
        "DATABASE_URL": f"postgresql+psycopg://budget:{password}@localhost:5432/budget_test"
    }
    override = (work / "docker-compose.override.yml").read_text()
    assert '"127.0.0.1:5432:5432"' in override

    for name in (".env", ".env.test"):
        assert stat.S_IMODE((work / name).stat().st_mode) == 0o600
    assert password not in output(result)
    assert token not in output(result)
    assert {p.name for p in work.iterdir()} == COPIED | {
        ".env",
        ".env.test",
        "docker-compose.override.yml",
    }


def test_env_changes_nothing_but_the_secrets(work: Path) -> None:
    run_make(work, ".env")
    env = parse(work / ".env")
    expected = (work / ".env.example").read_text()
    expected = expected.replace(":POSTGRES_PASSWORD@", f":{env['POSTGRES_PASSWORD']}@")
    expected = expected.replace(
        "\nPOSTGRES_PASSWORD=", f"\nPOSTGRES_PASSWORD={env['POSTGRES_PASSWORD']}"
    )
    expected = expected.replace("\nAPI_TOKEN=", f"\nAPI_TOKEN={env['API_TOKEN']}")

    assert (work / ".env").read_text() == expected


def test_second_run_changes_nothing(work: Path) -> None:
    run_make(work, *FILE_TARGETS)
    names = [".env", ".env.test", "docker-compose.override.yml"]
    before = {n: ((work / n).read_bytes(), (work / n).stat().st_mtime_ns) for n in names}

    result = run_make(work, *FILE_TARGETS)

    assert result.returncode == 0, output(result)
    after = {n: ((work / n).read_bytes(), (work / n).stat().st_mtime_ns) for n in names}
    assert after == before


def test_existing_env_test_is_kept_even_when_inputs_are_newer(work: Path) -> None:
    """A hand-edited .env.test is kept as long as its password still matches .env."""
    seed_env(work)
    edited = f"SOMETHING=else\nDATABASE_URL=postgresql+psycopg://budget:{SENTINEL_PW}@localhost:5433/mine\n"
    (work / ".env.test").write_text(edited)
    os.utime(work / ".env.test", (1_000_000_000, 1_000_000_000))
    for name in (".env", ".env.example", ".env.test.example", "Makefile"):
        os.utime(work / name, None)

    result = run_make(work, *FILE_TARGETS)

    assert result.returncode == 0, output(result)
    assert (work / ".env.test").read_text() == edited


def test_existing_override_is_kept(work: Path) -> None:
    seed_env(work)
    (work / "docker-compose.override.yml").write_text("custom: true\n")
    os.utime(work / "docker-compose.override.yml", (1_000_000_000, 1_000_000_000))

    result = run_make(work, *FILE_TARGETS)

    assert result.returncode == 0, output(result)
    assert (work / "docker-compose.override.yml").read_text() == "custom: true\n"


def test_existing_env_is_never_overwritten(work: Path) -> None:
    (work / ".env").write_text("anything at all\n")
    os.utime(work / ".env", (1_000_000_000, 1_000_000_000))

    run_make(work, ".env")

    assert (work / ".env").read_text() == "anything at all\n"


def test_env_test_takes_the_password_from_env(work: Path) -> None:
    seed_env(work)

    result = run_make(work, *FILE_TARGETS)

    assert result.returncode == 0, output(result)
    assert parse(work / ".env.test")["DATABASE_URL"] == (
        f"postgresql+psycopg://budget:{SENTINEL_PW}@localhost:5432/budget_test"
    )
    assert SENTINEL_PW not in output(result)
    assert SENTINEL_TOKEN not in output(result)


def broken_env(variant: str) -> str:
    good = f"DATABASE_URL=x\nPOSTGRES_PASSWORD={SENTINEL_PW}\nAPI_TOKEN={SENTINEL_TOKEN}\n"
    return {
        "empty-password": good.replace(SENTINEL_PW, ""),
        "missing-password": f"DATABASE_URL=x\nAPI_TOKEN={SENTINEL_TOKEN}\n",
        "duplicate-password": good + "POSTGRES_PASSWORD=other\n",
        "blank-password": good.replace(SENTINEL_PW, "   "),
        "quoted-password": good.replace(SENTINEL_PW, f'"{SENTINEL_PW}"'),
        "export-password": good.replace("POSTGRES_PASSWORD", "export POSTGRES_PASSWORD"),
        "at-sign-password": good.replace(SENTINEL_PW, "pass@word"),
        "slash-password": good.replace(SENTINEL_PW, "pass/word"),
        "dollar-password": good.replace(SENTINEL_PW, "pass$word"),
        "hash-password": good.replace(SENTINEL_PW, "pass#word"),
    }[variant]


@pytest.mark.parametrize(
    "variant",
    [
        "empty-password",
        "missing-password",
        "duplicate-password",
        "blank-password",
        "quoted-password",
        "export-password",
        "at-sign-password",
        "slash-password",
        "dollar-password",
        "hash-password",
    ],
)
def test_bad_password_is_refused_before_env_test_exists(work: Path, variant: str) -> None:
    (work / ".env").write_text(broken_env(variant))

    result = run_make(work, *FILE_TARGETS)

    assert result.returncode != 0
    assert "POSTGRES_PASSWORD" in result.stderr
    assert not (work / ".env.test").exists()
    assert SENTINEL_TOKEN not in output(result)


def test_empty_token_is_refused_by_name(work: Path) -> None:
    (work / ".env").write_text(f"DATABASE_URL=x\nPOSTGRES_PASSWORD={SENTINEL_PW}\nAPI_TOKEN=\n")

    result = run_make(work, "env-check")

    assert result.returncode != 0
    assert "API_TOKEN" in result.stderr
    assert SENTINEL_PW not in output(result)


def test_a_token_with_a_url_breaking_character_is_refused(work: Path) -> None:
    (work / ".env").write_text(
        f"DATABASE_URL=x\nPOSTGRES_PASSWORD={SENTINEL_PW}\nAPI_TOKEN=tok%en\n"
    )

    result = run_make(work, "env-check")

    assert result.returncode != 0
    assert "API_TOKEN" in result.stderr


def test_safe_punctuation_in_a_secret_is_accepted(work: Path) -> None:
    seed_env(work, password="Abc-123_x.y~z", token="tok-en_1.2~3")

    assert run_make(work, "env-check").returncode == 0


def test_an_env_test_with_another_password_is_refused(work: Path) -> None:
    """Regenerating .env must not leave a stale .env.test silently failing the tests."""
    seed_env(work)
    stale = (work / ".env.test.example").read_text().replace(":POSTGRES_PASSWORD@", ":oldpassword@")
    (work / ".env.test").write_text(stale)

    result = run_make(work, "env-check")

    assert result.returncode != 0
    assert ".env.test" in result.stderr
    assert SENTINEL_PW not in output(result)
    assert "oldpassword" not in output(result)
    assert (work / ".env.test").read_text() == stale


def test_an_env_test_made_from_env_passes_the_check(work: Path) -> None:
    seed_env(work)
    assert run_make(work, *FILE_TARGETS).returncode == 0

    assert run_make(work, "env-check").returncode == 0


def test_temporary_files_are_git_ignored() -> None:
    ignored = (REPO / ".gitignore").read_text().splitlines()

    for pattern in (".env.tmp.*", ".env.test.tmp.*", "docker-compose.override.tmp.*"):
        assert pattern in ignored


def test_env_check_passes_on_a_complete_env(work: Path) -> None:
    seed_env(work)

    assert run_make(work, "env-check").returncode == 0


@pytest.mark.parametrize("stub", ["exit 1", "echo not-hex"])
def test_a_broken_openssl_leaves_no_env(
    work: Path, tmp_path_factory: pytest.TempPathFactory, stub: str
) -> None:
    bin_dir = tmp_path_factory.mktemp("bin")
    openssl = bin_dir / "openssl"
    openssl.write_text(f"#!/bin/sh\n{stub}\n")
    openssl.chmod(0o755)

    result = run_make(work, *FILE_TARGETS, path=f"{bin_dir}:{os.environ['PATH']}")

    assert result.returncode != 0
    assert "openssl" in result.stderr
    assert {p.name for p in work.iterdir()} == COPIED


def test_dry_run_prints_no_secret_and_writes_nothing(work: Path) -> None:
    seed_env(work)
    fresh = work.parent / (work.name + "-fresh")
    fresh.mkdir()
    for name in COPIED:
        shutil.copy(REPO / name, fresh / name)

    seeded = run_make(work, "-n", *FILE_TARGETS)
    unseeded = run_make(fresh, "-n", *FILE_TARGETS)

    assert seeded.returncode == 0, output(seeded)
    assert SENTINEL_PW not in output(seeded)
    assert SENTINEL_TOKEN not in output(seeded)
    assert unseeded.returncode == 0, output(unseeded)
    assert {p.name for p in fresh.iterdir()} == COPIED


def test_help_lists_the_targets(work: Path) -> None:
    result = run_make(work)

    assert result.returncode == 0, output(result)
    for target in (
        "help",
        "dev",
        "sync",
        "env-check",
        "db",
        "migrate",
        "check",
        "test",
        "run",
        "worker",
        "frontend",
        "types",
    ):
        assert re.search(rf"^\s+{target}\s+\S", result.stdout, re.MULTILINE)


def test_dev_runs_its_steps_in_order(work: Path) -> None:
    result = run_make(work, "-n", "dev")

    assert result.returncode == 0, output(result)
    steps = re.findall(r"^\S*make (\S.*)$", result.stdout, re.MULTILINE)
    assert steps == [
        "sync",
        ".env.test docker-compose.override.yml",
        "env-check",
        "db",
        "migrate",
        "check",
    ]


def test_worker_runs_the_worker_module(work: Path) -> None:
    result = run_make(work, "-n", "worker")

    assert result.returncode == 0, output(result)
    assert re.search(r"^uv run python -m app\.worker$", result.stdout, re.MULTILINE)
