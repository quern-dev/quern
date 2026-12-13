"""Typing into and clearing text fields.

`type_text` and `clear_text`: finding the field, typing over the right
backend, reading back what the field holds, and explaining a failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from server.device.ios import coredevice_ax
from server.device.ios.coredevice_ax import (
    AppExitedDuringRead,
)
from server.device.ios.coredevice_input import types_on_us_keys
from server.device.ui.keyboard import (
    _BACKEND_FAILURE_TOOLS,
    _inserted_into,
    _keyboard_correction,
)
from server.device.ui.lookup import (
    WEB_CUT_SHORT_MISS_NOTE,
    _joined,
)
from server.device.ui_elements import (
    find_element,
    get_tap_point,
)
from server.models import (
    DeviceError,
    UIElement,
)

#: Logged under controller_ui's name, as before these methods moved here.
logger = logging.getLogger("server.device.controller_ui")


class TextInputMixin:
    """Typing into and clearing text fields.

    A mixin of `DeviceControllerUI`; see its docstring for the attributes
    it relies on.
    """

    async def type_text(
        self,
        text: str,
        udid: str | None = None,
        label: str | None = None,
        identifier: str | None = None,
        snapshot_depth: int | None = None,
    ) -> dict:
        """Type text, into a named field if one is given.

        Without a target this types wherever the keyboard is pointed and cannot
        report whether that was anywhere: keystrokes are fire-and-forget, and
        nothing in the accessibility tree says which element has focus. On a
        screen with no text field at all it still succeeds, having typed into
        nothing.

        Naming the field buys certainty -- it is located, tapped, typed into,
        and read back, so a mismatch is an error rather than a silence. That
        costs a fresh tree read, around 1.8s natively and 2s for web content,
        which is why it is asked for rather than assumed.
        """
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)
        # A named field not on a device where a push read crashed an app
        # (#669): its reads go through WDA until the server restarts, and
        # keystrokes over HID with no push to read the field back -- and no
        # correction -- arrived as kana on a Japanese keyboard and were only
        # reported (phase 4 run). Untargeted typing reads nothing, so it stays.
        crashed = self._crash_latched(resolved)
        if (self._coredevice_serves(resolved) and snapshot_depth is None
                and not (crashed and (label or identifier))):
            return await self._type_over_coredevice(resolved, text, label, identifier)
        if not (label or identifier):
            await self._ui_backend(resolved).type_text(resolved, text)
            self._invalidate_ui_cache(resolved)
            return {"udid": resolved, "verified": False}

        target = await self._find_text_field(
            resolved, label=label, identifier=identifier, snapshot_depth=snapshot_depth,
        )
        before = target.value or ""
        cx, cy = get_tap_point(target)
        await self._ui_backend(resolved).tap(resolved, cx, cy)
        # A tap on a freshly presented field does not always take focus, and
        # anything typed before it does is lost silently. Give it a moment, then
        # confirm from the value rather than assuming.
        await asyncio.sleep(0.3)
        await self._ui_backend(resolved).type_text(resolved, text)
        self._invalidate_ui_cache(resolved)
        await asyncio.sleep(0.3)

        after = await self._read_field_value(
            resolved, target, label, identifier, snapshot_depth=snapshot_depth,
        )
        secure = self._is_secure_field(target)
        outcome = self._typing_outcome(before, after, text, secure)
        if outcome != "landed":
            raise DeviceError(
                self._typing_failure(outcome, before, after, text, label or identifier, secure),
                tool=self._backend_name(resolved),
            )
        result: dict = {"udid": resolved, "verified": True}
        if not secure:
            # What the field holds now, so a caller can compare for itself.
            # Never for a secure field, which reports dots.
            result["value"] = after
        if crashed and self._coredevice_serves(resolved) and snapshot_depth is None:
            # Said on the answer: this phone's typing was over CoreDevice, and
            # a caller sees `input` disappear with nothing else to say why.
            result["note"] = (
                f"Typed through WDA: a screen read crashed {', '.join(sorted(crashed))} "
                "on this device (#669), so its screens, and typing into a named "
                "field, go through WDA until the server restarts.")
        return result

    async def _type_over_coredevice(self, udid: str, text: str, label: str | None,
                                    identifier: str | None) -> dict:
        """`type_text` on a phone driven over CoreDevice (#664).

        Typed as US key positions on a virtual HID keyboard, so the app sees
        real keystrokes and its editing callbacks run. The phone decodes them
        with its own keyboard and input method, which nothing reports, so a
        named field is read back from the push; text that did not arrive as
        meant -- a Japanese keyboard turned "Hello abc #@" into "Helloあbc＃＠"
        -- is then set through the accessibility service, and the answer says
        so. So is text with a character no US key types. A password field is
        never set that way: its dots cannot confirm what was set.
        """
        hid = self.coredevice_input
        if not (label or identifier):
            # Untargeted: nothing to read back, so nothing to correct. Text no
            # US key types goes through WDA, as anything HID cannot send does.
            via = await hid.type_text(udid, text)
            # Taken whatever served it: a clipboard left holding the text is
            # said even when the typing then went through WDA (#784 review).
            clipboard = hid.take_note(udid)
            self._invalidate_ui_cache(udid)
            result = {"udid": udid, "verified": False, "input": via}
            if via == hid.TOOL_NAME and not types_on_us_keys(text):
                # Pasted (#780): one change to the app, not a keystroke each.
                result["note"] = _joined(
                    "Pasted, since the text has a character no US key types: put on the "
                    "phone's clipboard and pasted with Cmd+V"
                    + ("." if clipboard else ", and the clipboard put back.")
                    + " The app saw one paste rather than a keystroke per character.",
                    clipboard)
            elif clipboard:
                result["note"] = clipboard
            elif via == hid.TOOL_NAME:
                # Said, not only documented: WDA inserted text exactly, and
                # keystrokes may not arrive as typed (#682 review).
                result["note"] = (
                    "Typed as keystrokes, which the phone's keyboard or input method "
                    "may change, with nothing to check it: name the field to have it "
                    "read back and corrected.")
            return result

        crashed_before = self._push_crashes(udid)
        try:
            target = await self._find_text_field(udid, label=label, identifier=identifier,
                                                 whole_screen=True)
        except DeviceError as e:
            # Most often the crash left no such field -- SpringBoard, or the
            # app relaunched -- and "no text field matching" would hide it.
            self._refuse_after_a_crash(udid, crashed_before, "typed", cause=e)
            raise
        self._refuse_after_a_crash(udid, crashed_before, "typed")
        before = target.value or ""
        secure = self._is_secure_field(target)
        cx, cy = get_tap_point(target)
        await hid.tap(udid, cx, cy)
        await asyncio.sleep(0.3)
        # What is typed: all of it when US keys type it, and always for a
        # password field (through WDA when they do not). Otherwise the part
        # they type, or a space when they type none of it -- something must
        # arrive for the read-back to show where the field's text sits.
        if secure or types_on_us_keys(text):
            keys = text
        else:
            keys = "".join(ch for ch in text if types_on_us_keys(ch)) or " "
        via = await hid.type_text(udid, keys) if keys else hid.TOOL_NAME
        # A password with a character no US key types is pasted whole: if the
        # clipboard could not be put back, it holds the password, and every
        # answer below says so -- without the text (#784 review).
        clipboard = hid.take_note(udid)
        self._invalidate_ui_cache(udid)
        await asyncio.sleep(0.3)
        after = await self._read_field_value(udid, target, label, identifier,
                                             whole_screen=True)
        outcome = self._typing_outcome(before, after, text, secure)
        result: dict = {"udid": udid, "verified": True, "input": via}
        correction = (None if secure or after is None or outcome == "landed"
                      # Only dots is a password field, marked or not: never
                      # set, and its dots are not a keyboard's change.
                      or (after and set(after) == {"\u2022"})
                      else _keyboard_correction(before, after, keys, text))
        if correction is not None and self._push_crashed_apps.get(udid):
            # The set reads the push, which has crashed an app on this device
            # (#669): not run again for a correction (#682 review).
            correction = None
        if correction is not None:
            # Set to what was meant, then read back again: the set reports
            # nothing of its own. The field is the one typed into by every
            # name it has -- an identifier shared by a reusable cell's fields
            # would otherwise send the text to another (#682 review) -- and
            # set_value refuses unless exactly one element answers to it.
            def same_field(e: dict) -> bool:
                if e.get("type") != target.type:
                    return False
                if target.identifier and e.get("AXUniqueId") != target.identifier:
                    return False
                return (e.get("AXLabel") or "") == (target.label or "")

            try:
                await coredevice_ax.set_value(udid, same_field, correction)
            except DeviceError as e:
                if isinstance(e, AppExitedDuringRead):
                    # The set's read is a push read: recorded, as every other
                    # read's crash is, so the next one goes through WDA (#669).
                    self._record_push_crash(udid, e.app)
                    raise DeviceError(
                        f"typed {len(keys)} characters into '{label or identifier}', "
                        f"which the phone's keyboard changed: the field held {after!r}. "
                        f"Setting it to the text crashed the app instead: {e}. "
                        + self._after_a_crash(udid) + " Read the screen again before acting.",
                        tool=e.tool) from e
                raise DeviceError(
                    f"typed {len(keys)} characters into '{label or identifier}', which "
                    f"the phone's keyboard changed: the field holds {after!r}. Setting "
                    f"it to the text instead failed, so it still may: {e}",
                    tool=e.tool) from e
            self._invalidate_ui_cache(udid)
            await asyncio.sleep(0.3)
            after = await self._read_field_value(udid, target, label, identifier,
                                                 whole_screen=True)
            outcome = self._typing_outcome(before, after, text, secure)
            if outcome == "landed" and after != correction:
                # Landed by `after == text` alone -- the field holds nothing
                # else -- where the set asked for more: not what was meant.
                outcome = "mismatch"
            result["set_through_accessibility"] = True
            result["note"] = (
                "The phone's keyboard or input method changed the keystrokes, or a "
                "character has no US key, so the text was set through the "
                "accessibility service. The app's editing callbacks "
                "(shouldChangeCharactersIn, formatters, input masks) did not run for it.")
        crashed = self._push_crash_log.get(udid, [])[crashed_before:]
        if crashed and outcome == "landed":
            # With no WDA the read back is the push's read of what the crash
            # left, where a field of the same name can hold the same text: no
            # evidence about this one (CodeRabbit on #707).
            raise DeviceError(
                f"typed {len(keys)} characters into '{label or identifier}', but reading "
                f"the field back crashed {', '.join(sorted(set(crashed)))} (#669), so what "
                "was read is the screen the crash left: whether the text stayed is "
                f"unknown. {self._after_a_crash(udid)} Read the screen again before "
                "acting." + (f" {clipboard}" if clipboard else ""), tool=via)
        if outcome != "landed":
            message = self._typing_failure(outcome, before, after, text,
                                           label or identifier, secure)
            if crashed:
                # Not the keyboard's doing, as the failure may read: the app
                # crashed after the keystrokes, reading the field back (#669).
                message = (f"{message.rstrip('.')}. Reading the field back crashed "
                           f"{', '.join(sorted(set(crashed)))} (#669), after the keystrokes: "
                           "what was typed is likely gone with it, and nothing was "
                           "corrected. Read the screen again before acting.")
            raise DeviceError(_joined(message, clipboard), tool=via)
        if not secure:
            result["value"] = after
        if clipboard:
            result["note"] = _joined(result.get("note"), clipboard)
        return result

    @staticmethod
    def _typing_outcome(before: str, after: str | None, text: str, secure: bool) -> str:
        """How the field's value moved: "landed", "unreadable", "unchanged",
        "short" (a secure field that did not grow by the text's length) or
        "mismatch" (it changed, but not to the old value with the text in it).

        The comparison is exact. iOS may rewrite typed text -- auto-
        capitalization made "qft" into "Qft" -- and that is reported as a
        mismatch rather than forgiven: in a case-sensitive field, a username
        or a code, the rewrite is the bug. Turn the rewriting off on the
        simulator instead.
        """
        if after is None:
            return "unreadable"
        if not text:
            # Nothing to type is nothing to miss; "did not change" would be a
            # failure reported for a no-op.
            return "landed"
        if after == before:
            return "unchanged"
        if secure:
            # A secure field reports dots, so the text itself is never visible;
            # the length is the only evidence available. iOS clears a secure
            # field when typing resumes after it regained focus, so holding
            # exactly the typed length is a landing too, not a loss.
            grew = len(after) >= len(before) + len(text)
            return "landed" if grew or len(after) == len(text) else "short"
        # Exactly the old value with the text inserted at one place -- the
        # caret can be anywhere -- or exactly the text. The second is an empty
        # field whose placeholder read as its value, or one the app cleared.
        # Containment, and then a rising occurrence count, each passed fields
        # that held something else: "hello" became "helloX" with "hello"
        # typed, and "ab" became "axa" with "a".
        if after == text or _inserted_into(before, after, text):
            return "landed"
        return "mismatch"

    @staticmethod
    def _typing_failure(
        outcome: str, before: str, after: str | None, text: str, field: str, secure: bool,
    ) -> str:
        """Says what happened, for each way it can go wrong.

        One message used to cover all of them, so a field that took the text
        and had iOS capitalize its first letter was reported as "its value did
        not change (0 characters before, 17 after)" -- contradicting itself.

        The typed text is never quoted: this is how passwords are entered, and
        error messages end up in logs and bug reports. The field's own value
        is shown instead, which is on screen anyway -- except for a secure
        field, which only ever reports dots.
        """
        typed = f"typed {len(text)} characters into '{field}'"
        if outcome == "unreadable":
            return (f"{typed} but could not read its value back afterwards, "
                    "so whether the text arrived is unknown.")
        if outcome == "unchanged":
            return (f"{typed} but its value did not change (still {len(before)} "
                    "characters). The tap may not have taken focus, or the field may "
                    "be read-only.")
        if outcome == "short":
            return (f"{typed} but the secure field now holds {len(after)} characters "
                    f"(it held {len(before)}). Keystrokes were lost, or focus moved while "
                    "typing.")
        shown = after if len(after) <= 200 else after[:200] + "…"
        where = ""
        added = after[len(before):] if after.startswith(before) else None
        if added is not None and text.startswith(added):
            # Every character that arrived was right; the rest never did.
            where = f" It received only the first {len(added)} of the {len(text)} characters."
        elif added is not None:
            differs = next(
                (i for i, (a, b) in enumerate(zip(added, text)) if a != b),
                min(len(added), len(text)),
            )
            where = f" The text it added differs from what was typed from character {differs + 1}."
        return (f"{typed} and its value changed, but not to its old value with the text "
                f"inserted: it now "
                f"holds {shown!r} ({len(after)} characters).{where} iOS may have rewritten "
                "it (auto-capitalization, auto-correction or smart punctuation), or "
                "keystrokes were lost.")

    def _matching_fields(self, elements: list[UIElement], label: str | None,
                         identifier: str | None) -> list[UIElement]:
        """Text fields matching every selector given."""
        fields = [e for e in elements if e.type.lower() in self._TEXT_FIELD_TYPES and e.frame]
        return find_element(fields, label=label, identifier=identifier)

    async def _find_text_field(
        self, udid: str, *, label: str | None, identifier: str | None,
        snapshot_depth: int | None = None, whole_screen: bool = False,
    ) -> UIElement:
        # Read fresh. A cached tree can describe a screen that has since
        # changed, and typing at stale coordinates would put the text in
        # whatever now occupies them -- which the read-back afterwards, looking
        # up the same selector, would not necessarily notice.
        # Captured before any await, for the reason given in `get_element`.
        backend = self._backend_name(udid)
        if self._web_overlay.get(udid):
            with contextlib.suppress(DeviceError):
                await self.get_web_content(udid=udid)
        # `whole_screen` lets the push read it (#664): only typing over
        # CoreDevice asks, which has no WDA to read with.
        elements, read_udid = await self.get_ui_elements(
            udid=udid, use_cache=False, snapshot_depth=snapshot_depth,
            whole_screen=whole_screen,
        )
        matches = self._matching_fields(elements, label, identifier)
        if not matches and (web := await self._web_pages_on_miss(
                read_udid, use_cache=False, snapshot_depth=snapshot_depth,
                whole_screen=whole_screen)) is not None:
            elements = web
            matches = self._matching_fields(elements, label, identifier)
        if not matches:
            hint = self._web_hint_for(read_udid, elements)
            cut = self._web_search_incomplete()
            raise DeviceError(
                # Phrased for the 404 mapping: anything else surfaces as a 500,
                # which reads as a broken server rather than a missing field.
                f"No element found: no text field matching "
                f"{label or identifier!r} to type into" + (f". {hint}" if hint else "")
                + (f". {WEB_CUT_SHORT_MISS_NOTE}" if cut else ""),
                tool=self._last_read_backend.get(read_udid, backend),
            )
        return matches[0]

    async def _read_field_value(
        self, udid: str, target: UIElement, label: str | None, identifier: str | None,
        snapshot_depth: int | None = None, whole_screen: bool = False,
    ) -> str | None:
        """The field's value now, read fresh.

        Web content needs re-reading through its own route: the overlay still
        holds the value from before the keystrokes, so consulting it would
        confirm whatever was already believed.
        """
        if (target.extra_attrs or {}).get("source") in ("web-inspector", "web-probe"):
            try:
                await self.get_web_content(udid=udid)
            except DeviceError as e:
                # Same rule as the read below, and this is its sibling four
                # lines up -- fixed one and left the other, which is the shape
                # this whole change is about. `get_web_content` does a native
                # tree read before its Web Inspector handling, so a broken
                # backend surfaces here first and would be swallowed into
                # "unreadable".
                if e.tool in _BACKEND_FAILURE_TOOLS:
                    raise
                return None
        try:
            elements, _ = await self.get_ui_elements(
                udid=udid, use_cache=False, snapshot_depth=snapshot_depth,
                whole_screen=whole_screen,
            )
        except DeviceError as e:
            # A read that could not happen is not a read that found nothing.
            #
            # `None` here means "unreadable", and the caller turns that into
            # "the tap may not have taken focus, or the field may be
            # read-only" -- a confident misdiagnosis. That was survivable
            # while sim-bridge raised `RuntimeError` and sailed past this
            # handler; now that it raises `DeviceError` (#178), a dead bridge
            # would be reported as a read-only field. Fixing one failure into
            # a more plausible wrong answer is worse than the failure.
            #
            # So a backend that is broken propagates, and only a device that
            # genuinely answered "nothing matched" reads as unreadable.
            if e.tool in _BACKEND_FAILURE_TOOLS:
                raise
            return None
        matches = self._matching_fields(elements, label, identifier)
        return (matches[0].value or "") if matches else None

    #: Lowercased. `TextView` is WDA's name for a UITextView, which the
    #: accessibility tree calls `TextArea` (spec §1.1); without it, `type_text`
    #: and `clear_text` refused every multi-line field read through WDA.
    _TEXT_FIELD_TYPES = frozenset(
        {"textfield", "securetextfield", "textarea", "textview", "searchfield"},
    )

    # Points in from the field's trailing edge for the caret-placing tap. Inside
    # the field, past the end of any text that fits.
    _CARET_EDGE_INSET = 8.0

    # Extra backspaces beyond the value's known length. The length can be a
    # moment stale, and an extra keystroke on an empty field does nothing.
    _DELETE_OVERSHOOT = 8

    # A ceiling on the work. At the bridge's ~63ms per keystroke, this is about
    # thirty seconds; a field longer than this wants a different approach, not a
    # longer wait.
    _MAX_DELETE = 500

    async def clear_text(
        self,
        udid: str | None = None,
        label: str | None = None,
        identifier: str | None = None,
        snapshot_depth: int | None = None,
    ) -> str:
        """Clear a text field: triple-tap to select, then Backspace.

        Name the field with `label` or `identifier` on any screen holding more
        than one. Without a selector this picks the first field that has a
        value, which is not the same thing as the focused field: on a sign-in
        form, clearing before typing the password finds the *email* field and
        empties that instead. It cannot tell which field has focus, because the
        accessibility tree does not report it.
        """
        resolved = await self.resolve_udid(udid)
        await self._warn_if_input_is_suppressed(resolved)

        # Over CoreDevice (#664): the field is found in the push and cleared
        # with keystrokes over HID, unless a WDA depth was asked for.
        coredevice = self._coredevice_serves(resolved) and snapshot_depth is None
        crashed_before = self._push_crashes(resolved)
        elements, _ = await self.get_ui_elements(
            udid=resolved, snapshot_depth=snapshot_depth, whole_screen=coredevice)
        self._refuse_after_a_crash(resolved, crashed_before, "cleared")
        text_fields = [
            e for e in elements
            if e.type.lower() in self._TEXT_FIELD_TYPES and e.frame
        ]

        target = None
        if label or identifier:
            matches = find_element(text_fields, label=label, identifier=identifier)
            if not matches:
                hint = self._web_hint_for(resolved, elements)
                raise DeviceError(
                    f"No text field matching {label or identifier!r} to clear"
                    + (f". {hint}" if hint else ""),
                    tool=self._backend_name(resolved),
                )
            target = matches[0]
        else:
            for tf in text_fields:
                if tf.value:
                    target = tf
                    break
            if target is None and text_fields:
                target = text_fields[0]

        if target is None or target.frame is None:
            raise DeviceError(
                "No text field found to clear",
                tool=self._backend_name(resolved),
            )

        cx = target.frame["x"] + target.frame["width"] / 2
        cy = target.frame["y"] + target.frame["height"] / 2
        backend = self._input_backend(resolved) if coredevice else self._ui_backend(resolved)

        # The triple-tap selects the whole value in a native text view --
        # measured at 60 characters to 0 in one call -- and is all that is
        # needed there.
        if (target.extra_attrs or {}).get("source") not in ("web-inspector", "web-probe"):
            await backend.select_all_and_delete(
                resolved, x=cx, y=cy, element_type=target.type,
                identifier=target.identifier,
            )
            self._invalidate_ui_cache(resolved)
            return resolved

        # A web input does not honour it: measured inside an
        # SFSafariViewController, one call took 26 characters to 25. Running it
        # here would achieve nothing except quietly editing a field this may be
        # about to refuse to clear. One tap, to put the caret in it.
        await backend.tap(resolved, cx, cy)
        await asyncio.sleep(0.2)

        # Attempted regardless of the cached length: `value` is an overlay
        # snapshot and can be stale, and this route verifies itself -- it
        # reports success only when the element's value is actually empty.
        if await self._clear_web_input(resolved):
            self._invalidate_ui_cache(resolved)
            return resolved

        remaining = len(target.value or "")
        if remaining > self._MAX_DELETE:
            # Refused before touching it. Sending the cap and reporting ok over
            # a value still partly there is the failure being fixed here.
            raise DeviceError(
                f"'{target.label or target.identifier}' holds {remaining} "
                f"characters, more than the {self._MAX_DELETE} this can clear by "
                "keystroke, and the Web Inspector could not reach the page to "
                "clear it directly. Reload the page, or make the web view "
                "inspectable.",
                tool=self._backend_name(resolved),
            )

        if remaining and hasattr(backend, "delete_backwards"):
            # Backspace only deletes behind the caret, so put it past the last
            # character first, then overshoot -- an extra keystroke on an empty
            # field does nothing, and the length may be a moment stale.
            edge_x = target.frame["x"] + target.frame["width"] - self._CARET_EDGE_INSET
            await backend.tap(resolved, min(edge_x, cx + target.frame["width"] / 2), cy)
            await asyncio.sleep(0.2)
            await backend.delete_backwards(resolved, remaining + self._DELETE_OVERSHOOT)

        self._invalidate_ui_cache(resolved)
        return resolved

    @staticmethod
    def _is_secure_field(target: UIElement) -> bool:
        """A password field, however the backend names it.

        WDA reports `SecureTextField`. The accessibility tree that sim-bridge
        and idb read reports a plain `TextField` with the subrole
        `AXSecureTextField` (element_types.py records that pairing), and the
        web reader maps `<input type="password">` to `SecureTextField`.
        Checking the type alone missed the simulator's, whose dots can never
        contain the typed text, and blamed auto-capitalization for it.
        """
        if target.type == "SecureTextField":
            return True
        return "securetextfield" in (target.role_description or "").lower()
