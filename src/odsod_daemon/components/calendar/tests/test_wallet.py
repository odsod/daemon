"""The Secret Service lookup: found, locked and missing, and no unlock."""

from __future__ import annotations

from typing import Any

import pytest
import secretstorage

from odsod_daemon.components.calendar import wallet

ATTRIBUTES = {"service": "odsod-daemon", "calendar": "work"}
URL = "https://calendar.example.com/private/secret.ics"


class FakeItem:
    def __init__(self, secret: bytes = URL.encode(), *, locked: bool = False) -> None:
        self.secret = secret
        self.locked = locked
        self.reads = 0

    def get_secret(self) -> bytes:
        self.reads += 1
        if self.locked:
            raise secretstorage.LockedException("locked")
        return self.secret


class FakeCollection:
    def __init__(
        self,
        *items: FakeItem,
        locked: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.items = list(items)
        self.locked = locked
        self.error = error
        self.searches: list[dict[str, str]] = []
        self.unlocks = 0

    def is_locked(self) -> bool:
        return self.locked

    def search_items(self, attributes: dict[str, str]) -> Any:
        if self.error is not None:
            raise self.error
        self.searches.append(attributes)
        return iter(self.items)

    def unlock(self) -> None:
        self.unlocks += 1


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeBus:
    """The session bus fakes: the login collection, and never a prompt."""

    def __init__(
        self,
        collection: FakeCollection | None = None,
        error: Exception | None = None,
    ) -> None:
        self.collection = collection
        self.error = error
        self.connection = FakeConnection()
        self.prompts = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeBus:
        def collection_for(connection: Any) -> FakeCollection:
            if self.error is not None:
                raise self.error
            assert self.collection is not None
            return self.collection

        def create(*args: Any, **kwargs: Any) -> None:
            self.prompts += 1

        monkeypatch.setattr(secretstorage, "dbus_init", lambda: self.connection)
        monkeypatch.setattr(secretstorage, "Collection", collection_for)
        monkeypatch.setattr(secretstorage, "get_default_collection", create)
        return self


def test_an_item_is_found_by_its_two_attributes() -> None:
    """The item of the source is read by its two attributes."""
    item = FakeItem()
    collection = FakeCollection(item)
    assert wallet.lookup("work", collection=collection) == wallet.Secret("found", URL)
    assert collection.searches == [ATTRIBUTES]
    assert item.reads == 1


def test_a_locked_collection_is_not_unlocked() -> None:
    item = FakeItem()
    collection = FakeCollection(item, locked=True)
    assert wallet.lookup("work", collection=collection) == wallet.Secret("locked")
    assert collection.unlocks == 0
    assert item.reads == 0


def test_a_locked_item_is_not_unlocked() -> None:
    collection = FakeCollection(FakeItem(locked=True))
    assert wallet.lookup("work", collection=collection) == wallet.Secret("locked")
    assert collection.unlocks == 0


def test_a_missing_item_gives_missing() -> None:
    collection = FakeCollection()
    assert wallet.lookup("work", collection=collection) == wallet.Secret("missing")
    assert collection.unlocks == 0


def test_a_missing_collection_gives_missing() -> None:
    collection = FakeCollection(error=secretstorage.ItemNotFoundException())
    assert wallet.lookup("work", collection=collection) == wallet.Secret("missing")


@pytest.mark.parametrize(
    "error",
    [
        secretstorage.SecretStorageException("gone"),
        ConnectionError("the secrets service restarted"),
    ],
)
def test_a_broken_wallet_gives_locked(error: Exception) -> None:
    collection = FakeCollection(error=error)
    assert wallet.lookup("work", collection=collection) == wallet.Secret("locked")


def test_an_empty_secret_counts_as_missing() -> None:
    collection = FakeCollection(FakeItem(b"  \n"))
    assert wallet.lookup("work", collection=collection) == wallet.Secret("missing")


def test_the_secret_is_stripped() -> None:
    collection = FakeCollection(FakeItem(f"  {URL}\n".encode()))
    assert wallet.lookup("work", collection=collection).url == URL


def test_the_login_collection_is_read_without_a_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = FakeBus(FakeCollection(FakeItem())).install(monkeypatch)
    assert wallet.lookup("work") == wallet.Secret("found", URL)
    assert bus.prompts == 0
    assert bus.connection.closed


def test_a_broken_bus_is_locked_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = FakeBus(error=ConnectionError("no secrets service")).install(monkeypatch)
    assert wallet.lookup("work") == wallet.Secret("locked")
    assert bus.prompts == 0
    assert bus.connection.closed


def test_a_missing_session_bus_is_locked(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise secretstorage.SecretServiceNotAvailableException("no bus")

    monkeypatch.setattr(secretstorage, "dbus_init", fail)
    assert wallet.lookup("work") == wallet.Secret("locked")


def test_a_missing_item_closes_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    collection = FakeCollection(error=secretstorage.ItemNotFoundException())
    bus = FakeBus(collection).install(monkeypatch)
    assert wallet.lookup("work") == wallet.Secret("missing")
    assert bus.connection.closed
