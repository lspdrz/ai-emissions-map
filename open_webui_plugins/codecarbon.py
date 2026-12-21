"""
title: Code Carbon Filter
author: Luis Pedraza
author_url: https://github.com/lspdrz/ai-emissions-map
version: 0.1.0
license: MIT
requirements: codecarbon==3.3.3
description: Shows the energy and carbon footprint of each response sent to a local LLM, measured with CodeCarbon.
"""

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from codecarbon import OfflineEmissionsTracker
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

# How often CodeCarbon samples the machine's power
MEASURE_POWER_SECONDS = 1
# A measurement whose reply never reached the outlet (stopped or failed) stops itself after this long.
ABANDONED_AFTER_SECONDS = 1800

# The Open WebUI Event Emitter function
Emitter = Callable[[dict[str, Any]], Awaitable[None]]
# The key used for tracking chat replies
ReplyKey = tuple[str, str]
# A reply's running measurement: its tracker, and the timer that stops it if the reply never ends.
RunningTracker = tuple[OfflineEmissionsTracker, threading.Timer]


def _number(value: float) -> str:
    return f"{value:.0f}" if value >= 10 else f"{value:.2g}"


def _reply_key(metadata: dict[str, Any] | None) -> ReplyKey | None:
    """The chat and message IDs of the reply, which Open WebUI gives the inlet and the outlet in their metadata."""
    metadata = metadata or {}
    chat_id = metadata.get("chat_id")
    message_id = metadata.get("message_id")
    return (chat_id, message_id) if chat_id and message_id else None


class Filter:
    class Valves(BaseModel):
        country_iso_code: str = Field(
            default="WOR",
            description="The country, as a three-letter ISO code (e.g. FRA, USA), whose grid powers the machine. An "
            "unknown code gets the world average.",
        )
        region: str = Field(
            default="",
            description="Optional: the state or province, in CodeCarbon's spelling (e.g. virginia).",
        )
        show_status: bool = Field(default=True, description="Show the grams of CO₂e as a line on the message.")
        show_source: bool = Field(default=True, description="Show the details as a source under the message.")

    def __init__(self) -> None:
        self.valves = self.Valves()
        self._trackers: dict[ReplyKey, RunningTracker] = {}

    async def inlet(
        self,
        body: dict[str, Any],
        __metadata__: dict[str, Any] | None = None,
        __event_emitter__: Emitter | None = None,
    ) -> dict[str, Any]:
        """Starts measuring before the request reaches the LLM."""
        key = _reply_key(__metadata__)
        if __event_emitter__ is None or key is None:
            return body
        # The same reply again (a retry): its first measurement is no longer wanted.
        previous = self._trackers.pop(key, None)
        if previous is not None:
            previous[1].cancel()
            await asyncio.to_thread(previous[0].stop)
        try:
            tracker = await asyncio.to_thread(self._start_tracker)
        except Exception as error:
            await self._status(__event_emitter__, f"Footprint unavailable: {error}")
            return body
        # If the reply never reaches the outlet, the tracker would sample the machine forever.
        timer = threading.Timer(ABANDONED_AFTER_SECONDS, self._abandon, args=(key, tracker))
        timer.daemon = True
        timer.start()
        self._trackers[key] = (tracker, timer)
        return body

    async def outlet(
        self,
        body: dict[str, Any],
        __event_emitter__: Emitter | None = None,
        __metadata__: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # An API caller has no chat to show it in.
        if __event_emitter__ is None:
            return body
        try:
            grams, source_lines = await self._measured(_reply_key(__metadata__))
        except Exception as error:
            # A filter's errors are otherwise logged at debug level and dropped: say why there is no footprint.
            await self._status(__event_emitter__, f"Footprint unavailable: {error}")
            return body
        if self.valves.show_status:
            await self._status(__event_emitter__, f"{grams} g CO₂e")
        if self.valves.show_source:
            await self._source(__event_emitter__, source_lines)
        return body

    def _start_tracker(self) -> OfflineEmissionsTracker:
        tracker = OfflineEmissionsTracker(
            country_iso_code=self.valves.country_iso_code.strip().upper(),
            region=self.valves.region.strip() or None,
            measure_power_secs=MEASURE_POWER_SECONDS,
            output_methods=[],
            allow_multiple_runs=True,
            log_level="error",
        )
        tracker.start()
        return tracker

    def _abandon(self, key: ReplyKey, tracker: OfflineEmissionsTracker) -> None:
        """Runs in the timer's thread: stops a reply's tracker, unless the outlet or a retry already took it."""
        running = self._trackers.get(key)
        if running is None or running[0] is not tracker or self._trackers.pop(key, None) is not running:
            return
        try:
            tracker.stop()
        except Exception:
            log.exception("Could not stop an abandoned measurement")

    async def _measured(self, key: ReplyKey | None) -> tuple[str, list[str]]:
        """CodeCarbon's measurement for a local LLM: the grams and the source's lines."""
        running = self._trackers.pop(key, None) if key else None
        if running is None:
            raise LookupError(
                f"No measurement was found for this reply (one is dropped after {ABANDONED_AFTER_SECONDS // 60} minutes)."
            )
        tracker, timer = running
        timer.cancel()
        await asyncio.to_thread(tracker.stop)
        data = tracker.final_emissions_data
        grams = _number(data.emissions * 1000)
        place = self.valves.country_iso_code.strip().upper() + (
            f", {self.valves.region.strip()}" if self.valves.region.strip() else ""
        )
        return grams, [
            f"{grams} g CO₂e, {_number(data.energy_consumed * 1000)} Wh, over {_number(data.duration)} s "
            f"(CodeCarbon, grid in {place}).",
            "This is the energy of the whole machine running Open WebUI while the reply was generated, including "
            "anything else it was doing, such as other replies. It does not include the hardware's embodied emissions.",
        ]

    async def _status(self, emit: Emitter, description: str) -> None:
        await emit({"type": "status", "data": {"description": description, "done": True, "hidden": False}})

    async def _source(self, emit: Emitter, source_lines: list[str]) -> None:
        await emit(
            {
                "type": "source",
                "data": {
                    "source": {"name": "CodeCarbon"},
                    # One document: Open WebUI heads each document with its own "Content".
                    "document": ["\n\n".join(source_lines)],
                    "metadata": [{"source": "CodeCarbon", "name": "CodeCarbon"}],
                },
            }
        )
