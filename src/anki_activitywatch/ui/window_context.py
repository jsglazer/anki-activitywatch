"""Works out which Anki window has focus and what it is showing."""

from typing import Any

from anki.collection import Collection
from aqt.addcards import NewAddCards
from aqt.browser.browser import Browser
from aqt.editcurrent import NewEditCurrent
from aqt.main import AnkiQt
from aqt.qt import QApplication, QWidget

from .. import collection_ops
from ..core.tracker import Context

# The legacy editors are on their way out of Anki; when they go, their windows simply aren't matched.
LEGACY_ADD: tuple[type[Any], ...] = ()
LEGACY_EDIT: tuple[type[Any], ...] = ()
try:
    from aqt.addcards_legacy import AddCards

    LEGACY_ADD = (AddCards,)
except ImportError:
    pass
try:
    from aqt.editcurrent_legacy import EditCurrent

    LEGACY_EDIT = (EditCurrent,)
except ImportError:
    pass


class BrowserDeckCache:
    """Remembers the Browser's most common deck until the selection (or a card's deck) changes, so a
    tick doesn't re-read every selected card. The add-on calls `invalidate` from Anki's hooks."""

    def __init__(self) -> None:
        self._key: tuple[int, int] | None = None
        self._deck: str | None = None

    def invalidate(self) -> None:
        self._key = None
        self._deck = None

    def deck(self, col: Collection, browser: Any) -> str | None:
        key = (id(col), id(browser))
        if self._key != key:
            self._deck = collection_ops.most_common_card_deck(col, list(browser.selected_cards()))
            self._key = key
        return self._deck


def current_context(mw: AnkiQt, browser_cache: BrowserDeckCache | None = None) -> Context | None:
    """The context of the focused Anki window, or None when Anki isn't in front, no collection is
    open, or the focused window isn't one we report (preferences, statistics, card info, …)."""
    col = mw.col
    if col is None:
        return None
    window: QWidget | None = QApplication.activeWindow()
    if window is None:
        return None

    if isinstance(window, Browser):
        cache = browser_cache or BrowserDeckCache()
        return Context("browse", cache.deck(col, window))
    if isinstance(window, LEGACY_ADD):
        return Context("add", collection_ops.deck_name(col, int(window.deck_chooser.selected_deck_id)))
    if isinstance(window, NewAddCards):
        # The experimental editor keeps its deck in the web view; the current deck is the closest guess.
        return Context("add", collection_ops.deck_name(col, int(col.decks.get_current_id())))
    if isinstance(window, (*LEGACY_EDIT, NewEditCurrent)):
        card: Any = getattr(getattr(window, "editor", None), "card", None)
        return Context("edit", collection_ops.card_deck(col, int(card.id)) if card is not None else None)
    if window is mw:
        return _main_window_context(mw)
    return None


def _main_window_context(mw: AnkiQt) -> Context | None:
    col = mw.col
    assert col is not None
    if mw.state == "review":
        card = mw.reviewer.card
        return Context("review", collection_ops.card_deck(col, int(card.id)) if card is not None else None)
    if mw.state == "overview":
        return Context("overview", collection_ops.deck_name(col, int(col.decks.get_current_id())))
    if mw.state == "deckBrowser":
        return Context("decks", collection_ops.deck_name(col, int(col.decks.get_current_id())))
    return None
