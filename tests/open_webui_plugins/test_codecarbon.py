import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from open_webui_plugins import codecarbon as plugin
from open_webui_plugins.codecarbon import Filter

# Each test replaces CodeCarbon's tracker with a fake set inside the test, and collects the events the filter emits.


def _fake_tracker(log: list[str]) -> type:
    class FakeTracker:
        def __init__(self, **kwargs: Any) -> None:
            log.append(f"{kwargs['country_iso_code']} {kwargs['region']}")
            self.final_emissions_data = SimpleNamespace(emissions=0.002, energy_consumed=0.004, duration=12.0)

        def start(self) -> None:
            log.append("start")

        def stop(self) -> None:
            log.append("stop")

    return FakeTracker


class _FakeTimer:
    """Stands in for threading.Timer. It never waits and never starts a thread: it only remembers what the filter
    asked for, and a test calls fire() to make the moment the time is up happen."""

    def __init__(self, interval: float, function: Any, args: tuple[Any, ...]) -> None:
        self.interval = interval  # how long the filter asked to wait
        self.function = function  # what the filter wants called when the time is up
        self.args = args
        self.daemon = False
        self.started = False
        self.cancelled = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.cancelled = True

    def fire(self) -> None:
        """The time is up: call what the filter asked to have called."""
        self.function(*self.args)


def _fake_timers(monkeypatch: pytest.MonkeyPatch) -> list[_FakeTimer]:
    """Makes the filter's timers fake, and returns the list they are added to, in the order the filter creates them.

    The filter calls `threading.Timer(...)`. Here its `threading` is replaced by an object whose only attribute is a
    `Timer` that builds a _FakeTimer, so the filter gets one without knowing, and the test can find it in the list."""
    timers: list[_FakeTimer] = []

    def make_timer(interval: float, function: Any, args: tuple[Any, ...]) -> _FakeTimer:
        timer = _FakeTimer(interval, function, args)
        timers.append(timer)
        return timer

    fake_threading = SimpleNamespace(Timer=make_timer)
    monkeypatch.setattr(plugin, "threading", fake_threading)
    return timers


def _emitter(events: list[dict[str, Any]]) -> Any:
    async def emit(event: dict[str, Any]) -> None:
        events.append(event)

    return emit


def test_a_reply_is_measured_from_the_inlet_to_the_outlet(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker(log))
    timers = _fake_timers(monkeypatch)
    f = Filter()
    f.valves.country_iso_code, f.valves.region = "usa", "virginia"
    asyncio.run(f.inlet({}, {"chat_id": "c", "message_id": "m"}, _emitter(events)))
    assert log == ["USA virginia", "start"]
    assert (timers[0].interval, timers[0].daemon, timers[0].started) == (plugin.ABANDONED_AFTER_SECONDS, True, True)
    body: dict[str, Any] = {}
    assert asyncio.run(f.outlet(body, _emitter(events), {"chat_id": "c", "message_id": "m"})) is body
    assert log[-1] == "stop"
    assert timers[0].cancelled
    assert f._trackers == {}
    assert events[0]["data"]["description"] == "2 g CO₂e"
    assert events[1]["data"]["source"]["name"] == "CodeCarbon"
    assert "4 Wh, over 12 s (CodeCarbon, grid in USA, virginia)" in events[1]["data"]["document"][0]


def test_the_valves_turn_the_status_and_the_source_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker([]))
    _fake_timers(monkeypatch)
    for status, source, shown in [(False, True, ["source"]), (True, False, ["status"])]:
        events: list[dict[str, Any]] = []
        f = Filter()
        f.valves.show_status, f.valves.show_source = status, source
        metadata = {"chat_id": "c", "message_id": "m"}
        asyncio.run(f.inlet({}, metadata, _emitter(events)))
        asyncio.run(f.outlet({}, _emitter(events), metadata))
        assert [e["type"] for e in events] == shown


def test_the_outlet_says_why_there_is_no_footprint() -> None:
    events: list[dict[str, Any]] = []
    asyncio.run(Filter().outlet({}, _emitter(events), {"chat_id": "c", "message_id": "m"}))
    assert "No measurement was found" in events[0]["data"]["description"]


def test_an_api_caller_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker(log))
    f = Filter()
    body: dict[str, Any] = {}
    metadata = {"chat_id": "c", "message_id": "m"}
    assert asyncio.run(f.inlet(body, metadata, None)) is body
    assert asyncio.run(f.outlet(body, None, metadata)) is body
    assert log == []


def test_an_abandoned_measurement_stops_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker(log))
    timers = _fake_timers(monkeypatch)
    f = Filter()
    metadata = {"chat_id": "c", "message_id": "m"}
    asyncio.run(f.inlet({}, metadata, _emitter(events)))
    timers[0].fire()
    assert log[-1] == "stop"
    assert f._trackers == {}
    asyncio.run(f.outlet({}, _emitter(events), metadata))
    assert "No measurement was found" in events[0]["data"]["description"]
    assert log.count("stop") == 1


def test_a_retry_replaces_the_first_measurement(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker(log))
    timers = _fake_timers(monkeypatch)
    f = Filter()
    metadata = {"chat_id": "c", "message_id": "m"}
    asyncio.run(f.inlet({}, metadata, _emitter([])))
    asyncio.run(f.inlet({}, metadata, _emitter([])))
    assert timers[0].cancelled
    assert log.count("start") == 2 and log.count("stop") == 1
    # The first timer firing late must not stop the second measurement.
    timers[0].fire()
    assert log.count("stop") == 1
    assert list(f._trackers) == [("c", "m")]


def test_a_reply_without_chat_and_message_ids_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    monkeypatch.setattr(plugin, "OfflineEmissionsTracker", _fake_tracker(log))
    asyncio.run(Filter().inlet({"chat_id": "c", "id": "m"}, {"chat_id": "", "message_id": "m"}, _emitter([])))
    assert log == []
