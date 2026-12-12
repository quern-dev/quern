"""Performance profiles: starting a recording and querying the trace."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from server.models.common import ENV_NAME, env_name_shown

#: What `start_profile`'s env takes besides a valid name (`ENV_NAME`): a
#: bounded count, and values that fit an argument.
PROFILE_ENV_MAX = 32
PROFILE_ENV_VALUE_MAX = 4096


class StartProfileRequest(BaseModel):
    """Request body for POST /api/v1/profiles (#245)."""

    bundle_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.-]+$")
    udid: str | None = None
    #: hitches, launch, memory, swiftui, concurrency, signposts, files,
    #: coredata and power are iOS's (Instruments templates), frames Android's.
    preset: Literal["hangs", "cpu", "hitches", "launch", "memory", "swiftui", "concurrency",
                    "signposts", "files", "coredata", "power", "frames"] = "hangs"
    #: Up to 300 s, or 1800 with window_s: a windowed trace stays small.
    time_limit_s: int = Field(default=30, ge=1, le=1800)
    #: iOS only (#616): keep just the last window_s to 2 x window_s seconds
    #: before the stop, as a flight recorder (`xctrace record --window`).
    window_s: int | None = Field(default=None, ge=5, le=60)
    #: iOS simulators only (#616): record the app as it is running, without
    #: relaunching it (`xctrace record --attach`), and leave it running.
    attach: bool = False
    #: iOS only (#616): environment variables for the launched app
    #: (`xctrace record --env`), such as a feature flag.
    env: dict[str, str] | None = Field(default=None, max_length=PROFILE_ENV_MAX)
    #: iOS only (#616): the app's dSYM (a .dSYM, its DWARF file, or a folder
    #: of dSYMs), to name a stripped build's frames in the summary. Owner key
    #: only: it is a path on the server's Mac.
    dsym_path: str | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("env")
    @classmethod
    def _env_names(cls, env: dict[str, str] | None) -> dict[str, str] | None:
        for name, value in (env or {}).items():
            if not ENV_NAME.fullmatch(name):
                raise ValueError(f"env name {env_name_shown(name)!r} must be letters, digits "
                                 "and _, not starting with a digit, with its value apart")
            if "\0" in value or len(value) > PROFILE_ENV_VALUE_MAX:
                raise ValueError(f"env {name}'s value must be at most "
                                 f"{PROFILE_ENV_VALUE_MAX} characters, with no NUL")
        return env

    @model_validator(mode="after")
    def _long_needs_window(self) -> StartProfileRequest:
        if self.window_s is None and self.time_limit_s > 300:
            raise ValueError("time_limit_s above 300 needs window_s (5 to 60), which keeps "
                             "only the end of the recording")
        return self


class QueryProfileRequest(BaseModel):
    """Query parameters for GET /api/v1/profiles/{id}/query (#616): one question
    of a finished iOS profile's trace, asked of xctrace itself. A list is
    repeated keys: `functions=a&functions=b`."""

    model_config = ConfigDict(populate_by_name=True)

    #: toc: the trace's tracks and the details each offers. tracks: the tracks
    #: of one dynamic type (`type`, e.g. "Process/Thread"). show: one detail.
    #: leak_stacks: a memory profile's leaks, each with where it was allocated.
    what: Literal["toc", "tracks", "show", "leak_stacks"] = "toc"
    type: str | None = Field(default=None, min_length=1)
    #: For show: a track path from toc or tracks, and exactly one detail name.
    track: str | None = Field(default=None, min_length=1)
    calltree: str | None = Field(default=None, min_length=1)
    summary: str | None = Field(default=None, min_length=1)
    #: `list` on the wire; renamed here so it does not shadow the builtin.
    list_: str | None = Field(default=None, min_length=1, alias="list")
    #: Finite and at most a day, so the nanoseconds xctrace is given stay an
    #: int: 1e300 or inf overflowed in the conversion to a bare 500 (review).
    time_start_s: float | None = Field(default=None, ge=0, le=86_400, allow_inf_nan=False)
    duration_s: float | None = Field(default=None, gt=0, le=86_400, allow_inf_nan=False)
    #: xctrace's call tree functions, e.g. invert-calltree, hide-system-libraries.
    functions: list[str] = Field(default_factory=list, max_length=16)
    #: "Column=value", as xctrace's --filter and --minimum-value take them.
    filters: list[str] = Field(default_factory=list, max_length=16)
    minimum_values: list[str] = Field(default_factory=list, max_length=16)
    sort: str | None = Field(default=None, min_length=1)
    ascending: bool = False
    #: A summary row's node id, and which focus action to follow.
    focus: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, min_length=1)
    #: Cut a call tree here, from xctrace's rows: deeper, or lighter, rows go.
    max_depth: int | None = Field(default=None, ge=1)
    min_weight_percent: float | None = Field(default=None, gt=0, le=100)
    max_chars: int = Field(default=20_000, ge=500, le=200_000)
    #: A stripped build's dSYM, to name its frames in a show or leak_stacks
    #: answer (#616). Owner key only: it is a path on the server's Mac.
    dsym_path: str | None = Field(default=None, min_length=1, max_length=4096)

    @model_validator(mode="after")
    def _one_question(self) -> QueryProfileRequest:
        details = [d for d in ("calltree", "summary", "list_") if getattr(self, d)]
        if self.what == "tracks" and not self.type:
            raise ValueError('what="tracks" needs type, a dynamic track shape from toc '
                             '(e.g. "Process/Thread")')
        if self.what == "show":
            if not self.track:
                raise ValueError('what="show" needs track, a path from toc or tracks')
            if len(details) != 1:
                raise ValueError('what="show" needs exactly one of calltree, summary or list')
        elif details or self.track:
            raise ValueError(f'track and a detail name go with what="show", not "{self.what}"')
        if self.what == "leak_stacks":
            # quern reads these itself, from two whole details: xctrace is
            # asked nothing a show's options would narrow.
            given = [n.rstrip("_") for n in ("type", "time_start_s", "duration_s", "sort",
                                             "focus", "title")
                     if getattr(self, n) is not None]
            given += [n for n in ("functions", "filters", "minimum_values") if getattr(self, n)]
            if given:
                raise ValueError(f'what="leak_stacks" takes only max_chars and dsym_path, not '
                                 f'{", ".join(given)}')
        calltree_only = [n for n in ("max_depth", "min_weight_percent") if getattr(self, n)]
        if calltree_only and not self.calltree:
            raise ValueError(f"{' and '.join(calltree_only)} cut a call tree: give calltree")
        if self.functions and not self.calltree:
            raise ValueError("functions apply to a call tree: give calltree")
        if self.title and not self.focus:
            raise ValueError("title picks a focus action: give focus too")
        if self.dsym_path and self.what not in ("show", "leak_stacks"):
            raise ValueError('dsym_path names frames in a show or leak_stacks answer, not '
                             f'in what="{self.what}"')
        # Each value goes to xctrace as an argument of its own option, so a
        # value that looks like an option is refused rather than handed over.
        for name in ("type", "track", "calltree", "summary", "list_", "sort", "focus", "title"):
            value = getattr(self, name)
            if value is not None and value.startswith("-"):
                raise ValueError(f"{name.rstrip('_')} may not start with '-'")
        for name in ("functions", "filters", "minimum_values"):
            if any(v.startswith("-") or not v for v in getattr(self, name)):
                raise ValueError(f"{name} entries may not be empty or start with '-'")
        return self
