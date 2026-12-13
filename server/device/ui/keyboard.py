"""Telling what the keyboard changed in a field from what was typed.
"""

from __future__ import annotations

#: Tools whose failure means the *backend* broke, not that the device
#: answered. Swallowing one of these turns "I could not look" into "I looked
#: and found nothing", which downstream reads as a fact about the app.
_BACKEND_FAILURE_TOOLS = frozenset({"sim-bridge", "idb", "wda", "u2"})


def _changed_by_keyboard(segment: str, keys: str) -> bool:
    """Whether `segment` is what the phone's keyboard or input method made of
    the ASCII `keys` (#664): characters outside ASCII where only ASCII was
    typed -- kana, full-width symbols -- and nothing that is neither. An app's
    own change (a phone-number mask's "-", a validator dropping a character,
    autocorrect's "the") is ASCII from ASCII and is not this.
    """
    return (keys.isascii() and not segment.isascii()
            and all(c in keys or not c.isascii() for c in segment))


def _keyboard_correction(before: str, after: str, keys: str, text: str) -> str | None:
    """What the field should be set to when typing `keys` (for `text`) turned
    `before` into `after`, or None when it should not be set at all (#664).

    Set only for what the phone did: its keyboard changed the keys, or quern
    typed only the part of `text` US keys type (`keys` then differs from it).
    Anything else -- an input mask, a validator, autocorrect rewriting an
    earlier word -- is the app's or iOS's doing, which a set would overwrite
    and report as success, so it stays an error as it is through WDA (#682
    review).

    Typing inserts, so a field that held `before` holds it around what arrived.
    When it does not, `before` was an empty field's placeholder, which the
    first key replaces: the field is set to `text` only if everything in it is
    the keyboard's making. And when where the keys went is ambiguous -- "ab"
    becoming "açab" could be either side of the "a" -- nothing is set rather
    than a guess.
    """
    def explained(segment: str) -> bool:
        return _changed_by_keyboard(segment, keys) or (keys != text and segment == keys)

    shortest = min(len(before), len(after))
    prefix = 0
    while prefix < shortest and before[prefix] == after[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shortest and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    if prefix + suffix < len(before):
        return text if explained(after) else None
    results = set()
    for k in range(len(before) - suffix, min(prefix, len(before)) + 1):
        inserted = after[k:len(after) - (len(before) - k)]
        if not explained(inserted):
            return None
        results.add(before[:k] + text + before[k:])
    return results.pop() if len(results) == 1 else None


def _inserted_into(before: str, after: str, text: str) -> bool:
    """Whether `after` is exactly `before` with `text` inserted at one place."""
    if len(after) != len(before) + len(text):
        return False
    start = after.find(text)
    while start != -1:
        if after[:start] + after[start + len(text):] == before:
            return True
        start = after.find(text, start + 1)
    return False
