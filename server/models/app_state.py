"""App state checkpoints and app plist reading, writing and watching."""

from __future__ import annotations

from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
)


class SaveAppStateRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/save."""

    bundle_id: str
    label: str
    description: str | None = None
    udid: str | None = None
    include_keychain: bool = False


class RestoreAppStateRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/restore."""

    bundle_id: str
    label: str
    udid: str | None = None
    include_keychain: bool | None = None


class ReadAppPlistRequest(BaseModel):
    """Request body for GET /api/v1/device/app/state/plist (query params only)."""

    bundle_id: str
    container: str
    plist_path: str
    key: str | None = None
    udid: str | None = None


#: A value the plist tools can store. Strict, so `true` stays a boolean and
#: `"1"` stays a string rather than being coerced to the other's type.
PlistScalar = StrictBool | StrictInt | StrictFloat | StrictStr


class SetAppPlistValueRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist."""

    bundle_id: str
    container: str
    plist_path: str
    key: str
    #: Scalars only, each kept as its own type. `object` let a list or null
    #: through to be stored as its Python repr -- "[1, 2]", "None" -- with a
    #: 200, which is a failure that reads as success.
    value: PlistScalar
    udid: str | None = None


class SetAppPlistValuesRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/batch."""

    bundle_id: str
    container: str
    plist_path: str
    values: dict[str, PlistScalar]
    udid: str | None = None


class StartPlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/start."""

    bundle_id: str
    container: str
    plist_path: str
    udid: str | None = None
    poll_interval: float = Field(default=1.0, ge=0.2, le=30.0)
    ignore_prefixes: list[str] = Field(default_factory=list)


class StopPlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/stop."""

    bundle_id: str
    container: str
    plist_path: str
    udid: str | None = None


class PlistWatchTarget(BaseModel):
    """A single plist to watch."""

    container: str
    plist_path: str
    ignore_prefixes: list[str] = Field(default_factory=list)


class ConfigurePlistWatchRequest(BaseModel):
    """Request body for POST /api/v1/device/app/state/plist/watch/configure."""

    bundle_id: str
    watches: list[PlistWatchTarget]


class ClearPlistWatchConfigRequest(BaseModel):
    """Request body for DELETE /api/v1/device/app/state/plist/watch/configure."""

    bundle_id: str


class DeleteAppPlistKeyRequest(BaseModel):
    """Request body for DELETE /api/v1/device/app/state/plist/key."""

    bundle_id: str
    container: str
    plist_path: str
    key: str
    udid: str | None = None
