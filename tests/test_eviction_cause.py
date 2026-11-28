"""A truncated log answer says what evicted it, and a device capture can be
narrowed by subsystem from its first line (#797).

From real use of beta.8: debugging touch delivery on an iPhone, a capture of
backboardd lost its TouchEvents lines within ~15 s, because backboardd's own
CoreBrightness subsystems logged several lines every ~100 ms and filled the
buffer. The answer said `truncated`, rightly, and nothing about why.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from server.config import ServerConfig
from server.main import create_app
from server.models import LogEntry, LogLevel, LogSource
from server.storage.ring_buffer import RingBuffer

HEADERS = {"Authorization": "Bearer test-key-12345"}


def _line(process="backboardd", *, sender="", subsystem="", level=LogLevel.DEBUG,
          source=LogSource.DEVICE, ago_s=0.0, message="x") -> LogEntry:
    return LogEntry(id=uuid.uuid4().hex, timestamp=datetime.now(UTC) - timedelta(seconds=ago_s),
                    device_id="PHONE", process=process, sender=sender, subsystem=subsystem,
                    level=level, message=message, source=source)


@pytest.fixture
def app():
    config = ServerConfig(api_key="test-key-12345", ring_buffer_size=20)
    app = create_app(config=config, enable_oslog=False, enable_crash=False, enable_proxy=False)
    from server.processing.ingestion_filter import IngestionFilter

    app.state.ingestion_filter = IngestionFilter()       # set by the lifespan, not run here
    return app


async def _get(app, path, **params):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(path, headers=HEADERS, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _the_797_case(app):
    """The tap's TouchEvents line, then CoreBrightness chatter that pushes it out."""
    buf = app.state.ring_buffer
    await buf.append(_line(subsystem="com.apple.BackBoard", message="destinations are now {}",
                           level=LogLevel.INFO, ago_s=30))
    for i in range(60):
        await buf.append(_line(sender="CoreBrightness", subsystem="com.apple.CoreBrightness.ALS",
                               ago_s=29 - i * 0.1))
    for i in range(10):
        await buf.append(_line(process="SpringBoard", subsystem="com.apple.SpringBoard",
                               ago_s=20 - i))


class TestTheNoteNamesTheCause:
    async def test_a_truncated_query_names_the_library_and_the_filter(self, app):
        await _the_797_case(app)
        since = (datetime.now(UTC) - timedelta(seconds=40)).isoformat()
        data = await _get(app, "/api/v1/logs/query", since=since, search="destinations")
        assert data["truncated"] is True and data["total"] == 0
        note = data["eviction_note"]
        assert note.startswith("Evicted mostly by backboardd (CoreBrightness): ")
        # Scoped: an unscoped call sets the global config, which a device
        # config outranks, so it would do nothing (review).
        assert 'set_log_filter(source: "device", exclude_subsystems: ["CoreBrightness"])' in note
        assert "device-quiet preset keeps it out too" in note    # an exclude, every level

    async def test_an_answer_that_is_whole_has_no_note(self, app):
        for _ in range(5):
            await app.state.ring_buffer.append(_line())
        data = await _get(app, "/api/v1/logs/query")
        assert data["truncated"] is False and data["eviction_note"] is None

    async def test_a_whole_tail_has_no_note(self, app):
        """A tail that got its newest N is not truncated, so says nothing."""
        await _the_797_case(app)
        data = await _get(app, "/api/v1/logs/query", limit=5, tail="true")
        assert len(data["entries"]) == 5
        assert data["truncated"] is False and data["eviction_note"] is None

    async def test_no_dominant_source_says_so_rather_than_blaming_one(self, app):
        buf = app.state.ring_buffer
        for i in range(60):                       # 12 processes, about 8% each
            await buf.append(_line(process=f"proc{i % 12}", ago_s=60 - i))
        data = await _get(app, "/api/v1/logs/query",
                          since=(datetime.now(UTC) - timedelta(seconds=120)).isoformat())
        assert data["truncated"] is True
        assert data["eviction_note"].startswith("No one source caused the eviction")
        assert "exclude_" not in data["eviction_note"]
        assert "proc" not in data["eviction_note"]          # none of them is named

    async def test_a_line_with_no_library_or_subsystem_suggests_its_process(self, app):
        buf = app.state.ring_buffer
        for i in range(40):
            await buf.append(_line(process="chattyd", ago_s=40 - i))
        data = await _get(app, "/api/v1/logs/query",
                          since=(datetime.now(UTC) - timedelta(seconds=60)).isoformat())
        assert ('set_log_filter(source: "device", exclude_processes: ["chattyd"])'
                in data["eviction_note"])
        assert "device-quiet" not in data["eviction_note"]

    async def test_the_summary_says_it_too(self, app):
        await _the_797_case(app)
        data = await _get(app, "/api/v1/logs/summary", window="5m")
        assert data["truncated"] is True
        assert "CoreBrightness" in data["eviction_note"]


async def _chatter(app, n=40, **line):
    buf = app.state.ring_buffer
    for i in range(n):
        await buf.append(_line(ago_s=n - i, **line))
    return await _get(app, "/api/v1/logs/query",
                      since=(datetime.now(UTC) - timedelta(seconds=n + 20)).isoformat())


class TestTheSuggestedCallKeepsTheCapture:
    """set_log_filter replaces its scope's config whole, so the suggestion
    carries that config's fields with the cause added (review)."""

    async def test_a_preset_in_use_is_kept_in_the_call(self, app):
        from server.processing.ingestion_filter import build_config

        app.state.ingestion_filter.update_filter(build_config(preset="device-quiet"),
                                                 source=LogSource.DEVICE)
        note = (await _chatter(app, sender="TouchChatter", subsystem="com.example.touch"))[
            "eviction_note"]
        assert ('exclude_subsystems: ["ColourSensorFilterPlugin", "CoreBrightness", '
                '"TouchChatter"]') in note
        assert 'quiet_subsystems: ["com.apple."], quiet_below: "error"' in note
        assert 'exclude_processes: ["SymptomEvaluator", ' in note
        assert "preset keeps" not in note           # it is the preset already

    async def test_the_preset_is_not_offered_to_a_capture_already_using_it(self, app):
        """Errors pass device-quiet's quiet rule; pointing to it again helps no one."""
        from server.processing.ingestion_filter import build_config

        app.state.ingestion_filter.update_filter(build_config(preset="device-quiet"),
                                                 source=LogSource.DEVICE)
        note = (await _chatter(app, subsystem="com.apple.chatty", level=LogLevel.ERROR))[
            "eviction_note"]
        assert '"com.apple.chatty"' in note and "preset keeps" not in note

    async def test_a_device_config_is_named_by_device(self, app):
        from server.processing.ingestion_filter import build_config

        app.state.ingestion_filter.update_filter(build_config(min_level=LogLevel.DEBUG),
                                                 device_id="PHONE")
        note = (await _chatter(app, process="chattyd"))["eviction_note"]
        assert ('set_log_filter(device_id: "PHONE", min_level: "debug", '
                'exclude_processes: ["chattyd"])') in note

    async def test_a_quiet_rule_is_not_claimed_to_keep_every_level_out(self, app):
        note = (await _chatter(app, subsystem="com.apple.chatty"))["eviction_note"]
        assert "keeps out its lines below error" in note
        assert "keeps it out too" not in note

    async def test_a_process_the_preset_excludes_is_said_to_be_covered(self, app):
        note = (await _chatter(app, process="wifid"))["eviction_note"]
        assert "device-quiet preset keeps it out too" in note

    async def test_a_process_the_preset_does_not_exclude_is_not(self, app):
        note = (await _chatter(app, process="chattyd"))["eviction_note"]
        assert "device-quiet" not in note


class TestNotAlwaysNameable:
    async def test_no_recent_match_says_the_cause_cannot_be_named(self):
        """An error evicted behind thousands of debug lines since is past the
        record; `truncated` with no note would read as "no idea" (review)."""
        from server.api.logs import eviction_note

        buf = RingBuffer(max_size=1)
        for _ in range(3):
            await buf.append(_line())
        note = eviction_note([buf], None, LogLevel.ERROR)
        assert note.endswith("matches this query, so the cause cannot be named.")

    async def test_a_blind_caller_is_not_told_another_devices_names(self, monkeypatch):
        from server import visibility
        from server.api.logs import eviction_note

        buf = RingBuffer(max_size=1)
        for _ in range(5):
            await buf.append(_line(process="secretd", sender="SecretKit"))
        epoch = datetime(2000, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(visibility, "data_view",
                            lambda: visibility.View(since={"OTHER": epoch}))
        note = eviction_note([buf], None, None)
        assert "secretd" not in note and "SecretKit" not in note
        assert "is one this caller may see" in note
        monkeypatch.setattr(visibility, "data_view",
                            lambda: visibility.View(since={"PHONE": epoch}))
        assert "secretd (SecretKit)" in eviction_note([buf], None, None)


class TestTheCauseIsCounted:
    async def test_evictions_are_counted_by_process_and_library(self):
        buf = RingBuffer(max_size=2)
        for e in [_line(sender="CoreBrightness", subsystem="com.apple.CoreBrightness.ALS"),
                  _line(sender="CoreBrightness", subsystem="com.apple.CoreBrightness.EDR"),
                  _line(process="SpringBoard", subsystem="com.apple.SpringBoard"),
                  _line(), _line()]:
            await buf.append(e)
        causes = buf.eviction_causes()
        # one library, two subsystems
        assert causes[("device", "PHONE", "backboardd", "CoreBrightness")] == 2
        assert causes[("device", "PHONE", "SpringBoard", "com.apple.SpringBoard")] == 1

    async def test_the_count_is_narrowed_like_the_query(self):
        """get_errors counts error evictions only: debug chatter is no cause."""
        buf = RingBuffer(max_size=1)
        for e in [_line(sender="CoreBrightness"), _line(process="crashy", level=LogLevel.ERROR),
                  _line()]:
            await buf.append(e)
        errors = buf.eviction_causes(min_level=LogLevel.ERROR)
        assert errors == {("device", "PHONE", "crashy", ""): 1}
        assert buf.eviction_causes(sources=[LogSource.SIMULATOR]) == {}

    async def test_the_record_is_bounded(self, monkeypatch):
        from server.storage import ring_buffer

        monkeypatch.setattr(ring_buffer, "RECENT_EVICTIONS", 3)
        buf = RingBuffer(max_size=1)
        for _ in range(10):
            await buf.append(_line())
        assert sum(buf.eviction_causes().values()) == 3


async def test_start_device_logging_takes_subsystem_filters(app, monkeypatch):
    """Narrow from the first line, as set_log_filter would, and say what was applied."""
    from server.processing.ingestion_filter import IngestionFilter
    from server.sources.device_log import PhysicalDeviceLogAdapter

    async def _resolve(udid):
        return "PHONE"

    async def _no_spawn(self):
        self._running = True

    app.state.device_controller = SimpleNamespace(
        resolve_udid=_resolve, _is_android=lambda u: False, _is_physical=lambda u: True,
        wda_client=SimpleNamespace(_device_os_versions={}))
    app.state.deduplicator = SimpleNamespace(process=lambda entry: None)
    app.state.ingestion_filter = IngestionFilter()
    monkeypatch.setattr(PhysicalDeviceLogAdapter, "start", _no_spawn)
    await app.state.ring_buffer.append(_line(sender="CoreBrightness"))
    await app.state.ring_buffer.append(_line(subsystem="com.apple.BackBoard"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/v1/device/logging/device/start", headers=HEADERS,
                                 json={"udid": "PHONE", "exclude_subsystems": ["CoreBrightness"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["filter_applied"] == {"exclude_subsystems": ["CoreBrightness"]}
    assert body["purged"] == 1 and body["preset_applied"] is None
    f = app.state.ingestion_filter
    assert not f.should_admit(_line(sender="CoreBrightness"))
    assert f.should_admit(_line(subsystem="com.apple.BackBoard"))
