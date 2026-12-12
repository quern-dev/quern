"""Rules applied to live traffic: intercepts, replays and mocks."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    Field,
    field_validator,
    model_validator,
)

from server.models.common import Redaction
from server.models.flows import FlowRequest
from server.models.proxy import InterceptRuleInfo


class InterceptSetRequest(BaseModel):
    """Request body for POST /api/v1/proxy/intercept."""

    pattern: str
    simulator_udid: str | None = None
    """Hold only this device's matching requests: a simulator's UDID, or an
    Android emulator's or phone's serial, told apart as for a scoped mock
    (#646). A request whose device cannot be determined is not held -- the
    intercept fails closed. Omit to hold every device's (owner key only)."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)


class HeldFlow(BaseModel):
    """A flow currently held by an intercept."""

    id: str
    held_at: datetime
    age_seconds: float
    request: FlowRequest
    rule_id: str | None = None
    """The intercept that held it."""


class InterceptStatusResponse(Redaction):
    """Response from GET /api/v1/proxy/intercept/held."""

    pattern: str | None = None
    """The every-device intercept's pattern, or None. Scoped ones are in
    `intercepts`."""
    intercepts: list[InterceptRuleInfo] = Field(default_factory=list)
    held_flows: list[HeldFlow] = Field(default_factory=list)
    total_held: int = 0


class ReleaseFlowRequest(BaseModel):
    """Request body for POST /api/v1/proxy/intercept/release."""

    flow_id: str
    # {headers?, body?, body_encoding?, url?, method?}. `body_encoding`
    # "base64" sends `body` as the bytes it encodes (#755); "utf-8" is text.
    modifications: dict | None = None


class ReplayRequest(BaseModel):
    """Request body for POST /api/v1/proxy/replay/{flow_id}."""

    modify_headers: dict[str, str] | None = None
    modify_body: str | None = None
    #: How `modify_body` is written (#755): "utf-8" text, or "base64" for a
    #: binary body -- a protobuf, an image -- as a flow shows one
    #: (`body_encoding: "base64"`). Sent as the bytes it encodes.
    modify_body_encoding: Literal["utf-8", "base64"] = "utf-8"


class ReplayResponse(BaseModel):
    """Response from POST /api/v1/proxy/replay/{flow_id}."""

    status: str  # "success" or "error"
    original_flow_id: str
    status_code: int | None = None
    error: str | None = None
    #: Headers whose redacted placeholders were put back to their real values
    #: before the replay went out (#742), and the note saying so.
    restored: list[str] | None = None
    note: str | None = None


_SIMULATOR_UDID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$",
)


#: An adb serial: `emulator-5554`, a phone's `8BAY0WCL7`, `192.168.1.9:5555`.
_ANDROID_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{1,127}$")


def is_simulator_scope(scope: str) -> bool:
    return bool(_SIMULATOR_UDID_RE.match(scope))


def _normalise_mock_scope(value: str | None) -> str | None:
    """A simulator UDID, upper-cased; an Android serial as adb spells it
    (#582); or None for an unscoped rule. The name stays `simulator_udid`.

    Refused rather than stored when malformed: a scoped rule matches only its
    device's requests and fails closed, so a typo would be a mock that
    silently never fires -- success and broken looking identical. Whether a
    serial names an Android device quern knows is checked by the route.
    """
    if value is None:
        return None
    text = value.strip() if isinstance(value, str) else ""
    if _SIMULATOR_UDID_RE.match(text):
        return text.upper()
    if _ANDROID_SERIAL_RE.match(text):
        return text
    raise ValueError(
        "simulator_udid must be a simulator UDID such as "
        "'32593887-01F3-47B8-AF34-B2D444DB37FA' or an Android serial such as "
        "'emulator-5554'; omit it to mock every device"
    )


class MockResponseSpec(BaseModel):
    """Specification for a mock HTTP response."""

    status_code: int = 200
    headers: dict[str, str] = Field(default_factory=lambda: {"content-type": "application/json"})
    body: str = ""


class SetMockRequest(BaseModel):
    """Request body for POST /api/v1/proxy/mocks.

    Accepts both nested and flat shapes:
      Nested: {"pattern": "...", "response": {"status_code": 200, "body": "..."}}
      Flat:   {"pattern": "...", "status_code": 200, "body": "..."}
    """

    pattern: str
    response: MockResponseSpec | None = None
    status_code: int | None = None
    headers: dict[str, str] | None = None
    body: str | None = None
    return_restored: bool = False
    """Also answer with `restored_response`: the real header and body values
    any redacted placeholders in `response` stood for (#751). The MCP asks,
    to keep a copy it can set on another server after a session switch,
    where the placeholders would be refused, and strips the field before
    showing the answer. The values are ones the caller could see with reveal."""
    simulator_udid: str | None = None
    """Apply the mock only to requests from this device: a simulator's UDID,
    or an Android emulator's or phone's serial (#582).

    Every other device's matching requests go through untouched, and are
    captured as usual. A request whose device cannot be determined is not
    mocked -- the rule fails closed. Omit to mock every device, as before."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)

    @model_validator(mode="after")
    def wrap_flat_fields(self) -> SetMockRequest:
        if self.response is None:
            self.response = MockResponseSpec(
                status_code=self.status_code if self.status_code is not None else 200,
                headers=self.headers or {"content-type": "application/json"},
                body=self.body or "",
            )
        self.status_code = None
        self.headers = None
        self.body = None
        return self


class UpdateMockRequest(BaseModel):
    """Request body for PATCH /api/v1/proxy/mocks/{rule_id}.

    Accepts both nested and flat shapes, same as SetMockRequest.
    """

    pattern: str | None = None
    response: MockResponseSpec | None = None
    status_code: int | None = None
    headers: dict[str, str] | None = None
    body: str | None = None
    return_restored: bool = False
    """Also answer with `restored_response`: the real header and body values
    any redacted placeholders in `response` stood for (#751). The MCP asks,
    to keep a copy it can set on another server after a session switch,
    where the placeholders would be refused, and strips the field before
    showing the answer. The values are ones the caller could see with reveal."""
    simulator_udid: str | None = None
    """Omit to keep the rule's scope; a UDID to scope it; null to unscope it.

    Omission preserves and naming overwrites, even with null -- the repo's
    rule for partial updates. Whether it was named is read from
    `model_fields_set`, because None alone cannot tell the two apart."""

    @field_validator("simulator_udid")
    @classmethod
    def _check_scope(cls, value: str | None) -> str | None:
        return _normalise_mock_scope(value)

    @model_validator(mode="after")
    def wrap_flat_fields(self) -> UpdateMockRequest:
        # Named, not merely non-null: omission preserves and naming overwrites,
        # even with null, which clears the field to the spec's value for it
        # (CodeRabbit). Only what was named, so the update leaves the rest of
        # the rule's response as it is (#574): filling in the defaults here
        # reset a 503 to 200 on a body-only update.
        named = [f for f in ("status_code", "headers", "body") if f in self.model_fields_set]
        if self.response is None and named:
            cleared = MockResponseSpec()
            self.response = MockResponseSpec(**{
                f: getattr(self, f) if getattr(self, f) is not None else getattr(cleared, f)
                for f in named})
        self.status_code = None
        self.headers = None
        self.body = None
        return self


class MockRuleInfo(BaseModel):
    """Info about an active mock rule."""

    rule_id: str
    pattern: str
    response: MockResponseSpec
    simulator_udid: str | None = None
    """The one device this rule applies to -- a simulator's UDID or an
    Android serial -- or None for every device."""
    client_ip: str | None = None
    """For a rule scoped to a physical Android phone: the Wi-Fi address its
    requests are matched by, as it was when the rule was set (#582). A phone
    that moves to another address needs the rule re-scoped (update_mock
    naming its serial again), which reads the address afresh."""
    owner: str | None = None
    """Who set it (#650): a client key's label, or "owner"; None when unknown."""
    session: str | None = None
    """The held session that set it, whose end ends it; None for one set with
    no session (curl, a script), which stays until cleared."""
    session_opened: str | None = None
    """When that session was opened (ISO 8601): one opening of a session name
    from the next, since a name can be opened again after it ended (#656)."""


class MockListResponse(BaseModel):
    """Response from GET /api/v1/proxy/mocks."""

    rules: list[MockRuleInfo] = Field(default_factory=list)
    total: int = 0
