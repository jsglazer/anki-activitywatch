"""The ui/ layer with fakes for `mw`, the focused window, QTimer and AWClient (no Qt event loop)."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from anki.collection import Collection

from anki_activitywatch.core.tracker import Context
from anki_activitywatch.ui import addon as addon_mod
from anki_activitywatch.ui import window_context as wc

ECON = "Class::2026B::Econ::Ch03"
DATA = "Data Concepts"


@pytest.fixture
def col(tmp_path: Path) -> Iterator[Collection]:
    c = Collection(str(tmp_path / "test.anki2"))
    yield c
    c.close()


def add_cards(col: Collection, deck: str, n: int) -> list[int]:
    did = col.decks.id(deck)
    assert did is not None
    model = col.models.by_name("Basic")
    assert model is not None
    ids = []
    for i in range(n):
        note = col.new_note(model)
        note["Front"] = f"{deck} {i}"
        col.add_note(note, did)
        ids.extend(int(c.id) for c in note.cards())
    return ids


class FakeBrowser:
    def __init__(self, cards: list[int]) -> None:
        self.cards = cards
        self.reads = 0

    def selected_cards(self) -> list[int]:
        self.reads += 1
        return self.cards


class FakeAddCards:
    def __init__(self, deck_id: int) -> None:
        self.deck_chooser = SimpleNamespace(selected_deck_id=deck_id)


class FakeNewAddCards:
    pass


class FakeEditCurrent:
    def __init__(self, card_id: int | None) -> None:
        self.editor = SimpleNamespace(card=SimpleNamespace(id=card_id) if card_id else None)


class FakeNewEditCurrent(FakeEditCurrent):
    pass


@pytest.fixture
def focus(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Swap the real Anki window classes for fakes; set `focus.window` to choose the focused window."""
    state = SimpleNamespace(window=None)
    monkeypatch.setattr(wc, "Browser", FakeBrowser)
    monkeypatch.setattr(wc, "LEGACY_ADD", (FakeAddCards,))
    monkeypatch.setattr(wc, "NewAddCards", FakeNewAddCards)
    monkeypatch.setattr(wc, "LEGACY_EDIT", (FakeEditCurrent,))
    monkeypatch.setattr(wc, "NewEditCurrent", FakeNewEditCurrent)
    monkeypatch.setattr(wc, "QApplication", SimpleNamespace(activeWindow=lambda: state.window))
    return state


def fake_mw(col: Collection | None, state: str = "deckBrowser", card: Any = None) -> Any:
    return SimpleNamespace(col=col, state=state, reviewer=SimpleNamespace(card=card))


# -- current_context ---------------------------------------------------------------------------------


def test_no_collection_or_no_focus_reports_nothing(col: Collection, focus: SimpleNamespace):
    focus.window = FakeBrowser([])
    assert wc.current_context(fake_mw(None)) is None
    focus.window = None
    assert wc.current_context(fake_mw(col)) is None
    focus.window = object()  # preferences, statistics, …
    assert wc.current_context(fake_mw(col)) is None


def test_browser_reports_most_common_selected_deck(col: Collection, focus: SimpleNamespace):
    cards = add_cards(col, ECON, 1) + add_cards(col, DATA, 2)
    focus.window = FakeBrowser(cards)
    assert wc.current_context(fake_mw(col)) == Context("browse", DATA)


def test_browser_deck_is_cached_until_invalidated(col: Collection, focus: SimpleNamespace):
    """Regression: every tick used to re-read and re-query the whole Browser selection."""
    browser = FakeBrowser(add_cards(col, ECON, 2))
    focus.window = browser
    cache = wc.BrowserDeckCache()
    mw = fake_mw(col)
    for _ in range(5):
        assert wc.current_context(mw, cache) == Context("browse", ECON)
    assert browser.reads == 1
    browser.cards = add_cards(col, DATA, 1)  # the selection changes…
    assert wc.current_context(mw, cache) == Context("browse", ECON)  # …unseen until the hook fires
    cache.invalidate()
    assert wc.current_context(mw, cache) == Context("browse", DATA)
    assert browser.reads == 2


def test_add_and_edit_windows(col: Collection, focus: SimpleNamespace):
    did = col.decks.id(DATA)
    assert did is not None
    (cid,) = add_cards(col, ECON, 1)
    mw = fake_mw(col)
    focus.window = FakeAddCards(int(did))
    assert wc.current_context(mw) == Context("add", DATA)
    col.decks.select(col.decks.id(ECON))  # type: ignore[arg-type]
    focus.window = FakeNewAddCards()
    assert wc.current_context(mw) == Context("add", ECON)
    focus.window = FakeEditCurrent(cid)
    assert wc.current_context(mw) == Context("edit", ECON)
    focus.window = FakeNewEditCurrent(None)
    assert wc.current_context(mw) == Context("edit", None)


def test_missing_legacy_editors_are_just_not_matched(col: Collection, focus: SimpleNamespace, monkeypatch):
    """Regression: the legacy editor modules were imported unguarded; Anki removing them would have
    stopped the add-on loading. With them gone, their windows are simply not reported."""
    monkeypatch.setattr(wc, "LEGACY_ADD", ())
    monkeypatch.setattr(wc, "LEGACY_EDIT", ())
    focus.window = FakeAddCards(1)
    assert wc.current_context(fake_mw(col)) is None


def test_main_window_states(col: Collection, focus: SimpleNamespace):
    (cid,) = add_cards(col, ECON, 1)
    col.decks.select(col.decks.id(DATA))  # type: ignore[arg-type]
    mw = fake_mw(col, "review", SimpleNamespace(id=cid))
    focus.window = mw
    assert wc.current_context(mw) == Context("review", ECON)
    mw.reviewer.card = None
    assert wc.current_context(mw) == Context("review", None)
    mw.state = "overview"
    assert wc.current_context(mw) == Context("overview", DATA)
    mw.state = "deckBrowser"
    assert wc.current_context(mw) == Context("decks", DATA)
    mw.state = "profileManager"
    assert wc.current_context(mw) is None


def test_legacy_imports_are_guarded():
    import aqt.addcards_legacy

    assert (aqt.addcards_legacy.AddCards,) == wc.LEGACY_ADD  # still present in this Anki


# -- Addon -------------------------------------------------------------------------------------------


class FakeTimer:
    def __init__(self, parent: Any = None) -> None:
        self.active = False
        self.ms: int | None = None
        self.timeout = SimpleNamespace(connect=lambda fn: None)

    def start(self, ms: int) -> None:
        self.active, self.ms = True, ms

    def stop(self) -> None:
        self.active = False

    def isActive(self) -> bool:  # noqa: N802 - Qt's name
        return self.active

    @staticmethod
    def singleShot(ms: int, fn: Any) -> None:  # noqa: N802 - Qt's name
        fn()


class FakeClient:
    made: list["FakeClient"] = []

    def __init__(self, url: str, interval: float) -> None:
        self.url, self.interval = url, interval
        self.started = self.stopped = False
        self.sent: list[Any] = []
        FakeClient.made.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def submit(self, hb: Any) -> None:
        self.sent.append(hb)


@pytest.fixture
def addon(col: Collection, focus: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    FakeClient.made = []
    monkeypatch.setattr(addon_mod, "QTimer", FakeTimer)
    monkeypatch.setattr(addon_mod, "qconnect", lambda signal, fn: None)
    monkeypatch.setattr(addon_mod, "AWClient", FakeClient)
    mw = fake_mw(col, "review", SimpleNamespace(id=add_cards(col, ECON, 1)[0]))
    mw.addonManager = SimpleNamespace(getConfig=lambda module: {"heartbeat_seconds": 5})
    focus.window = mw
    a = addon_mod.Addon(mw, "anki_activitywatch")
    a.start()
    return a


def test_tick_reports_the_focused_context(addon: Any):
    client = FakeClient.made[-1]
    assert client.started and addon.timer.ms == 5000
    assert client.sent and client.sent[-1].context == Context("review", ECON)


def test_config_change_restarts_with_new_settings(addon: Any):
    old, old_tracker = addon.client, addon.tracker
    n = len(old.sent)
    addon._on_config({"activitywatch_url": "http://aw.example:5601/", "heartbeat_seconds": 10})
    assert old.stopped
    assert old_tracker.current is None and len(old.sent) == n + 1  # event closed before the restart
    new = addon.client
    assert new is not old and new.started
    assert (new.url, new.interval) == ("http://aw.example:5601", 10.0)
    assert addon.timer.active and addon.timer.ms == 10000
    assert new.sent and new.sent[-1].context == Context("review", ECON)


def test_config_change_without_a_collection_or_disabled_does_not_start(addon: Any):
    addon.mw.col = None
    addon._on_config({})
    assert not addon.client.started and not addon.timer.active
    addon.mw.col = object()
    addon._on_config({"enabled": False})
    assert not addon.client.started and not addon.timer.active


def test_selection_change_invalidates_the_browser_cache(addon: Any, col: Collection, focus: SimpleNamespace):
    browser = FakeBrowser(add_cards(col, DATA, 1))
    focus.window = browser
    addon.tick()
    addon.tick()
    assert browser.reads == 1
    addon._selection_changed()  # what browser_did_change_row calls
    assert browser.reads == 2
    assert addon.client.sent[-1].context == Context("browse", DATA)
