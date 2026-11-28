"""The ``.env`` loader: explicit ``load_env`` and the automatic load on import."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from papertrade_india import load_env
from papertrade_india.infrastructure.env import PACKAGE_ENV_VARS, autoload


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _clean_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    # monkeypatch restores os.environ after each test, including keys the
    # loader added.
    for key in ("PT_A", "PT_B", "PT_C", "PT_D", "PT_E", *PACKAGE_ENV_VARS):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(os, "environ", os.environ.copy())


def test_loads_pairs_and_returns_names_in_file_order(tmp_path: Path) -> None:
    path = _write(tmp_path, "PT_A=one\nPT_B=two\n")

    assert load_env(path) == ["PT_A", "PT_B"]
    assert os.environ["PT_A"] == "one"
    assert os.environ["PT_B"] == "two"


def test_missing_file_sets_nothing(tmp_path: Path) -> None:
    assert load_env(tmp_path / "absent.env") == []


def test_default_path_is_dotenv_in_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "PT_A=here\n")
    monkeypatch.chdir(tmp_path)

    assert load_env() == ["PT_A"]


def test_existing_variable_wins_unless_override(tmp_path: Path) -> None:
    path = _write(tmp_path, "PT_A=from-file\n")
    os.environ["PT_A"] = "from-shell"

    assert load_env(path) == []
    assert os.environ["PT_A"] == "from-shell"

    assert load_env(path, override=True) == ["PT_A"]
    assert os.environ["PT_A"] == "from-file"


def test_comments_blanks_export_and_quotes(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "# a comment\n"
        "\n"
        "export PT_A=plain\n"
        'PT_B="double quoted # not a comment"\n'
        "PT_C='single quoted'\n"
        "PT_D=value # trailing comment\n"
        "PT_E=abc#def\n",
    )

    assert load_env(path) == ["PT_A", "PT_B", "PT_C", "PT_D", "PT_E"]
    assert os.environ["PT_A"] == "plain"
    assert os.environ["PT_B"] == "double quoted # not a comment"
    assert os.environ["PT_C"] == "single quoted"
    assert os.environ["PT_D"] == "value"
    # A '#' with no space before it is part of the value (tokens can hold one).
    assert os.environ["PT_E"] == "abc#def"


def test_empty_value_does_not_mask_a_variable_set_elsewhere(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, "PT_A=\nPT_B=''\nPT_C=real\n")
    os.environ["PT_A"] = "from-shell"

    assert load_env(path, override=True) == ["PT_C"]
    assert os.environ["PT_A"] == "from-shell"
    assert "PT_B" not in os.environ


def test_malformed_lines_are_skipped_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = _write(tmp_path, "not a pair\n1BAD=x\nPT A=x\nPT_A=ok\n")

    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        assert load_env(path) == ["PT_A"]

    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 3
    assert all("is not KEY=VALUE" in w for w in warnings)


def test_values_are_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = _write(tmp_path, "PT_A=super-secret-token\nbroken super-secret-two\n")

    with caplog.at_level(logging.DEBUG, logger="papertrade_india"):
        load_env(path)

    assert "super-secret" not in caplog.text


def test_file_with_a_byte_order_mark(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfPT_A=bom\n")

    assert load_env(path) == ["PT_A"]
    assert os.environ["PT_A"] == "bom"


def test_provider_picks_up_a_loaded_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from papertrade_india.providers.finnhub import FinnhubProvider

    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    path = _write(tmp_path, "FINNHUB_API_KEY=loaded-from-file\n")

    assert load_env(path) == ["FINNHUB_API_KEY"]
    assert FinnhubProvider()._api_key == "loaded-from-file"


# ── Automatic load on import ──────────────────────────────────────────


def test_only_limits_the_load_to_the_named_keys(tmp_path: Path) -> None:
    path = _write(tmp_path, "PT_A=one\nPT_B=two\n")

    assert load_env(path, only={"PT_B"}) == ["PT_B"]
    assert "PT_A" not in os.environ


def test_autoload_sets_only_this_packages_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(
        tmp_path,
        "DATABASE_URL=postgres://elsewhere\n"
        "OPENAI_API_KEY=someone-elses-key\n"
        "UPSTOX_ACCESS_TOKEN=tok\n"
        "FINNHUB_API_KEY=fin\n",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PAPERTRADE_INDIA_NO_DOTENV", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert autoload() == ["UPSTOX_ACCESS_TOKEN", "FINNHUB_API_KEY"]
    assert "DATABASE_URL" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ


def test_autoload_never_overrides_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(tmp_path, "UPSTOX_ACCESS_TOKEN=from-file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PAPERTRADE_INDIA_NO_DOTENV", raising=False)
    os.environ["UPSTOX_ACCESS_TOKEN"] = "from-shell"

    assert autoload() == []
    assert os.environ["UPSTOX_ACCESS_TOKEN"] == "from-shell"


@pytest.mark.parametrize("flag", ["1", "true", "YES", "on"])
def test_autoload_can_be_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str,
) -> None:
    _write(tmp_path, "UPSTOX_ACCESS_TOKEN=tok\n")
    monkeypatch.chdir(tmp_path)
    os.environ["PAPERTRADE_INDIA_NO_DOTENV"] = flag

    assert autoload() == []
    assert "UPSTOX_ACCESS_TOKEN" not in os.environ


def test_autoload_without_a_file_or_with_odd_lines_is_quiet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PAPERTRADE_INDIA_NO_DOTENV", raising=False)
    assert autoload() == []

    _write(tmp_path, "some other tool's line\nUPSTOX_ACCESS_TOKEN=tok\n")
    with caplog.at_level(logging.WARNING, logger="papertrade_india"):
        assert autoload() == ["UPSTOX_ACCESS_TOKEN"]
    assert caplog.records == []


def test_autoload_covers_every_variable_the_package_reads() -> None:
    import re

    src = Path(__file__).resolve().parents[2] / "src" / "papertrade_india"
    used: set[str] = set()
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        used |= set(re.findall(r'os\.(?:environ\.get|getenv)\(\s*"([A-Z_]+)"', text))
        used |= set(re.findall(r'_ENV = "([A-Z_]+)"', text))
    used.discard("PAPERTRADE_INDIA_NO_DOTENV")

    assert used <= PACKAGE_ENV_VARS, sorted(used - PACKAGE_ENV_VARS)


def test_importing_the_package_loads_the_key_file(tmp_path: Path) -> None:
    import subprocess
    import sys

    _write(tmp_path, "FINNHUB_API_KEY=from-import\nDATABASE_URL=nope\n")
    src = Path(__file__).resolve().parents[2] / "src"
    env = {
        k: v for k, v in os.environ.items()
        if k not in PACKAGE_ENV_VARS
        and k not in ("PAPERTRADE_INDIA_NO_DOTENV", "DATABASE_URL")
    }
    env["PYTHONPATH"] = str(src)
    code = (
        "import os, papertrade_india;"
        "print(os.environ.get('FINNHUB_API_KEY'), os.environ.get('DATABASE_URL'))"
    )

    out = subprocess.run(  # noqa: S603 - fixed interpreter and literal code
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True,
    )

    assert out.stdout.split() == ["from-import", "None"]
