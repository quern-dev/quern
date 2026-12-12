"""Build results: diagnostics, test summaries, binaries and build records."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import (
    BaseModel,
    Field,
    field_validator,
)


class BuildDiagnostic(BaseModel):
    """A single build error or warning."""

    file: str = ""
    line: int | None = None
    column: int | None = None
    severity: str = "error"  # "error" or "warning"
    message: str = ""


class TestFailure(BaseModel):
    """A single failing test case."""

    class_name: str = ""
    method: str = ""
    duration: float = 0.0
    message: str = ""


class TestSummary(BaseModel):
    """Summary of test execution."""

    passed: int = 0
    failed: int = 0
    total: int = 0
    duration: float = 0.0
    failures: list[TestFailure] = Field(default_factory=list)


class WarningGroup(BaseModel):
    """Warnings grouped by message pattern."""

    message: str
    count: int
    files: list[str] = Field(default_factory=list)


class BuildBinary(BaseModel):
    """One Mach-O file in a built app, as a crash report would name it."""

    path: str = Field(
        description="Relative to the .app: 'MyApp.debug.dylib', 'Frameworks/X.framework/X'",
    )
    uuids: dict[str, str] = Field(
        default_factory=dict, description="UUID per architecture, as crash reports print it",
    )
    built_here: bool = Field(
        default=False,
        description="Compiled by this build: its debug map names object files on this Mac. "
                    "A vendored framework's names its vendor's build machine.",
    )
    dsym: str = Field(default="", description="The dSYM kept for it (device builds)")
    dwarf: str = Field(
        default="",
        description="The DWARF file inside `dsym` that is this binary's: what `atos -o` takes. "
                    "One dSYM can cover several binaries, and atos given the bundle may read "
                    "the wrong one and resolve nothing.",
    )
    dsym_error: str = Field(default="", description="Why a dSYM could not be made")
    dsym_warnings: list[str] = Field(
        default_factory=list,
        description="dsymutil's warnings: the dSYM was kept but may be incomplete",
    )


class BuildRecord(BaseModel):
    """A build quern made, kept after the next build overwrites DerivedData (#326)."""

    build_id: str
    created_at: datetime
    project_path: str
    scheme: str
    configuration: str
    platform: str = Field(description="'iphoneos' or 'iphonesimulator'")
    app_path: str = Field(description="Where the .app was built; the next build replaces it")
    bundle_id: str = ""
    executable: str = Field(default="", description="CFBundleExecutable")
    version: str = Field(default="", description="CFBundleShortVersionString")
    build_number: str = Field(default="", description="CFBundleVersion")
    binaries: list[BuildBinary] = Field(default_factory=list)
    installed_on: list[str] = Field(default_factory=list)
    dsyms_expired: bool = Field(
        default=False,
        description="Its dSYMs were removed: only the newest device builds of a scheme keep them",
    )
    error: str = Field(default="", description="The record could not be written")
    notes: list[str] = Field(default_factory=list)
    mapping: str = Field(
        default="",
        description="Android: the R8 mapping.txt kept for it, which retraces its Java frames",
    )
    mapping_id: str = Field(
        default="", description="Android: the mapping's pg_map_id, which R8 stamps into the app",
    )
    version_codes: list[str] = Field(
        default_factory=list,
        description="Android: every APK's versionCode; ABI splits give each APK its own",
    )
    minified: bool | None = Field(
        default=None,
        description="Android: whether R8 built the APK (its marker in the dex); null if unknown",
    )

    @field_validator("created_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        # A record without an offset read as naive, and comparing it with the
        # aware ones raised TypeError in retention -- on every build after.
        return value if value.tzinfo else value.replace(tzinfo=UTC)


class EnvironmentProblem(BaseModel):
    """Something about the machine, not the code, that stops a build (#347).

    Reported rather than fixed: an agent can act on an option itself (pass a
    JDK it was shown, add a Gradle argument) or put the choice to the user --
    installing a JDK or editing their settings is theirs to decide.
    """

    kind: str = Field(description="'jdk', 'toolchain_jdk', 'android_sdk', 'sdk_packages', "
                                  "'ndk', 'gradle_wrapper', 'gradle_distribution' or 'signing'")
    summary: str
    found: list[str] = Field(default_factory=list,
                             description="What was found while looking, e.g. each JDK")
    options: list[str] = Field(default_factory=list,
                               description="Ways to fix it, most direct first")


class BuildResult(BaseModel):
    """Parsed result from an xcodebuild invocation."""

    succeeded: bool = False
    errors: list[BuildDiagnostic] = Field(default_factory=list)
    warnings: list[BuildDiagnostic] = Field(default_factory=list)
    warning_groups: list[WarningGroup] = Field(default_factory=list)
    warning_count: int = 0
    tests: TestSummary | None = None
    raw_line_count: int = 0
    summary: str = ""

    def generate_summary(self) -> str:
        """Generate a concise text summary of the build result."""
        if not self.succeeded:
            parts = [f"Build failed. {len(self.errors)} error(s)."]
            for err in self.errors[:5]:
                loc = err.file
                if err.line:
                    loc += f":{err.line}"
                parts.append(f"  {loc}: {err.message}" if loc else f"  {err.message}")
            if len(self.errors) > 5:
                parts.append(f"  ... and {len(self.errors) - 5} more")
            return "\n".join(parts)

        parts = ["Build succeeded."]
        if self.warning_count == 0:
            parts.append(f"Clean build, {self.raw_line_count} lines parsed.")
        elif self.warning_groups and len(self.warning_groups) < self.warning_count:
            parts.append(
                f"{self.warning_count} warnings "
                f"({len(self.warning_groups)} unique groups), "
                f"{self.raw_line_count} lines parsed."
            )
        else:
            parts.append(f"{self.warning_count} warning(s), {self.raw_line_count} lines parsed.")

        if self.tests:
            t = self.tests
            parts.append(f"Tests: {t.passed} passed, {t.failed} failed ({t.duration:.1f}s).")
            for f in t.failures[:3]:
                parts.append(f"  FAIL: {f.class_name}.{f.method}: {f.message}")
            if len(t.failures) > 3:
                parts.append(f"  ... and {len(t.failures) - 3} more failures")

        return " ".join(parts)
