"""``odsodctl calendar check``: the wallet, the fetch and what it never prints."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.calendar import wallet
from odsod_daemon.lib import clock

RUNNER = CliRunner()
START = datetime(2026, 12, 1, tzinfo=UTC).timestamp()


@pytest.fixture(autouse=True)
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed testdata is dated 2026-12-01, so the check sees that day."""
    monkeypatch.setattr(clock, "wall", lambda: START)


def configure(root: Path, *names: str) -> None:
    (root / "config" / "config.json").write_text(
        json.dumps({"calendar": {"sources": [{"name": name} for name in names]}})
    )


def lookup(monkeypatch: pytest.MonkeyPatch, secret: wallet.Secret) -> None:
    monkeypatch.setattr(
        "odsod_daemon.components.calendar.wallet.lookup", lambda name: secret
    )


def test_a_found_source_reports_the_fetch_and_the_count(
    fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 0
    assert "work: wallet found; fetch ok; occurrences next 24 h: 2" in result.stdout
    assert fake_feed.gets == 1
    # It writes nothing: no stream and no health file.
    assert not (temp_root / "state" / "events" / "calendar").exists()
    assert not (temp_root / "run" / "health" / "calendar.json").exists()


def test_the_json_report(
    fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))
    result = RUNNER.invoke(app, ["calendar", "check", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "sources": [
            {"name": "work", "wallet": "found", "fetch": "ok", "events": 2, "ok": True}
        ]
    }


def test_an_http_error_fails_with_the_service_reason(
    fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_feed.statuses["secret.ics"] = 403
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 1
    assert "work: wallet found; fetch HTTP 403; occurrences next 24 h: -" in (
        result.stdout
    )


@pytest.mark.parametrize("state", ["locked", "missing"])
def test_a_wallet_problem_skips_the_fetch(
    state: str, fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret(state))  # type: ignore[arg-type]
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 1
    assert f"work: wallet {state}; fetch -; occurrences next 24 h: -" in result.stdout
    assert fake_feed.gets == 0


def test_each_source_gets_its_own_line(
    fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(temp_root, "work", "personal")
    secrets = {
        "work": wallet.Secret("found", fake_feed.url()),
        "personal": wallet.Secret("locked"),
    }
    monkeypatch.setattr(
        "odsod_daemon.components.calendar.wallet.lookup", lambda name: secrets[name]
    )
    result = RUNNER.invoke(app, ["calendar", "check", "--json"])

    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert [source["ok"] for source in data["sources"]] == [True, False]
    assert [source["name"] for source in data["sources"]] == ["work", "personal"]


def test_no_sources_says_so_and_exits_zero(temp_root: Path) -> None:
    configure(temp_root)
    result = RUNNER.invoke(app, ["calendar", "check"])
    assert result.exit_code == 0
    assert "no calendar sources configured" in result.stdout
    assert json.loads(RUNNER.invoke(app, ["calendar", "check", "--json"]).stdout) == {
        "sources": []
    }


@pytest.mark.parametrize("status", [200, 403])
def test_the_url_and_titles_never_reach_the_output(
    status: int, fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0025: the check prints no URL, no path and no event title."""
    fake_feed.statuses["secret.ics"] = status
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))
    for extra in ([], ["--json"]):
        result = RUNNER.invoke(app, ["calendar", "check", *extra])
        for hidden in ("secret.ics", "token", "Teams call", "Weekly sync"):
            assert hidden not in result.stdout


@pytest.mark.parametrize(
    "url",
    ["not a url", "http://127.0.0.1:abc/secret.ics"],
)
def test_a_bad_stored_url_fails_without_a_fetch(
    url: str, fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad secret is `bad URL`: urlsplit misses some, httpx rejects them."""
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", url))
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 1
    assert "work: wallet found; fetch bad URL; occurrences next 24 h: -" in (
        result.stdout
    )
    assert fake_feed.gets == 0
    assert "secret.ics" not in result.stdout


def test_a_feed_that_does_not_parse_fails(
    fake_feed: Any, temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_feed.files["secret.ics"] = b"not a calendar"
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 1
    assert "work: wallet found; fetch bad feed; occurrences next 24 h: -" in (
        result.stdout
    )
    assert fake_feed.gets == 1


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "unreachable"),
    ],
)
def test_a_transport_failure_names_the_reason(
    failure: Exception,
    reason: str,
    fake_feed: Any,
    temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(temp_root, "work")
    lookup(monkeypatch, wallet.Secret("found", fake_feed.url()))

    def broken(url: str) -> bytes:
        raise failure

    monkeypatch.setattr("odsod_daemon.components.calendar.service.fetch", broken)
    result = RUNNER.invoke(app, ["calendar", "check"])

    assert result.exit_code == 1
    assert f"work: wallet found; fetch {reason}; occurrences next 24 h: -" in (
        result.stdout
    )
