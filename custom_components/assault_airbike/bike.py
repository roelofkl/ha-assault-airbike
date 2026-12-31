"""BLE connection and ride tracking for the Assault AirBike."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CHAR_DATA,
    CHAR_MODE,
    CHAR_STATE,
    DOMAIN,
    EVENT_RIDE_FINISHED,
    MAX_HOLD_SAMPLES,
    NOTIFY_CHARS,
    STATE_NAMES,
)

_LOGGER = logging.getLogger(__name__)
RETRY_SECONDS = 20
RESUME_SECONDS = 600  # a ride stays open this long after the connection drops
SAVE_SECONDS = 30  # how often an open ride is saved, so a restart can carry on
STORAGE_VERSION = 1
SAMPLES = ("speed", "cadence", "power")


def _held_max(values: list[float], n: int = MAX_HOLD_SAMPLES) -> float:
    """Highest value sustained for n consecutive samples (console-style max)."""
    if not values:
        return 0
    if len(values) < n:
        return min(values)
    return max(min(values[i : i + n]) for i in range(len(values) - n + 1))


class AirBike:
    """One bike: keeps a BLE connection while auto-connect is on."""

    def __init__(self, hass: HomeAssistant, address: str, name: str) -> None:
        self.hass = hass
        self.address = address.upper()
        self.name = name
        self.client: BleakClientWithServiceCache | None = None
        self.connected = False
        self.auto_connect = True
        self.state = "off"
        self.mode: str | None = None
        self.live: dict[str, Any] = self._zero_live()
        self.last_ride: dict[str, Any] = {}
        self.totals = {"distance_km": 0.0, "kcal": 0}
        self._listeners: set[Callable[[], None]] = set()
        self._last_attempt = 0.0
        self._unsub: CALLBACK_TYPE | None = None
        self._connect_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._token: object | None = None  # identifies the current connection
        self._ride: dict[str, Any] | None = None
        # console counters in the last packet seen: elapsed, distance (m), kcal
        self._prev = (0, 0, 0)
        self._seen_at: datetime | None = None
        self._first_packet = True  # next packet is the first one of a connection
        self._awaiting_resume = False  # ride open, but no data since the drop
        self._unsub_resume: CALLBACK_TYPE | None = None
        self._done_elapsed: int | None = None  # bike repeats its final packet after a ride
        self._code = 0
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{self.address.replace(':', '').lower()}"
        )
        self._last_save = 0.0
        self.totals_loaded = False

    @staticmethod
    def _zero_live() -> dict[str, Any]:
        return {"speed": 0.0, "cadence": 0.0, "power": 0, "distance": 0,
                "calories": 0, "elapsed": 0}

    # listeners -----------------------------------------------------------
    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(cb)
        return lambda: self._listeners.discard(cb)

    @callback
    def _update(self) -> None:
        for cb in list(self._listeners):
            cb()

    # storage -------------------------------------------------------------
    async def async_load(self) -> None:
        """Restore the totals, the console counters and any ride still open."""
        data = await self._store.async_load()
        if not data:
            return
        self.totals = {
            "distance_km": float(data["totals"]["distance_km"]),
            "kcal": int(data["totals"]["kcal"]),
        }
        self.totals_loaded = True
        self._prev = tuple(data["prev"])
        self._done_elapsed = data["done_elapsed"]
        self.mode = data["mode"]
        if data["seen_at"]:
            self._seen_at = dt_util.parse_datetime(data["seen_at"])
        if data["ride"]:
            self._ride = {**data["ride"], "start": dt_util.parse_datetime(data["ride"]["start"])}
            self._wait_for_resume()

    @callback
    def _snapshot(self) -> dict[str, Any]:
        ride = self._ride
        return {
            "totals": dict(self.totals),
            "prev": list(self._prev),
            "done_elapsed": self._done_elapsed,
            "mode": self.mode,
            "seen_at": self._seen_at.isoformat() if self._seen_at else None,
            "ride": {**ride, "start": ride["start"].isoformat()} if ride else None,
        }

    @callback
    def _save(self, now: bool = False) -> None:
        if now or time.monotonic() - self._last_save >= SAVE_SECONDS:
            self._last_save = time.monotonic()
            self._store.async_delay_save(self._snapshot, 1)

    @callback
    def on_ha_stop(self, _event: Event) -> None:
        # the store writes pending data at the very end of the shutdown
        self._store.async_delay_save(self._snapshot, SAVE_SECONDS)

    @callback
    def async_set_total(self, field: str, value: float) -> None:
        """Correct a lifetime total."""
        self.totals[field] = int(value) if field == "kcal" else float(value)
        self._save(now=True)
        self._update()

    # lifecycle -----------------------------------------------------------
    async def async_start(self) -> None:
        self._unsub = bluetooth.async_register_callback(
            self.hass,
            self._on_advert,
            bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=True),
            bluetooth.BluetoothScanningMode.ACTIVE,
        )
        if bluetooth.async_address_present(self.hass, self.address, connectable=True):
            self._start_connect()

    async def async_stop(self) -> None:
        """Unload: an open ride is kept, so a reload can carry on with it."""
        self._stopped = True
        if self._unsub:
            self._unsub()
            self._unsub = None
        await self._cancel_connect()
        await self._drop_client()
        self._cancel_resume_timer()
        await self._store.async_save(self._snapshot())

    async def _cancel_connect(self) -> None:
        """Stop a connection attempt that is under way, or it would connect later."""
        task, self._connect_task = self._connect_task, None
        if task and not task.done():
            task.cancel()
            await asyncio.wait([task])

    async def _drop_client(self) -> None:
        client, token = self.client, self._token
        if client:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        if token:
            self._handle_disconnect(token)

    async def async_set_auto_connect(self, on: bool) -> None:
        self.auto_connect = on
        if on:
            self._last_attempt = 0
            if bluetooth.async_address_present(self.hass, self.address, connectable=True):
                self._start_connect()
        else:
            await self._cancel_connect()
            await self._drop_client()
            self._end_open_ride()
        self._update()

    @callback
    def _on_advert(self, info: bluetooth.BluetoothServiceInfoBleak, change: Any) -> None:
        if time.monotonic() - self._last_attempt > RETRY_SECONDS:
            self._start_connect()

    @callback
    def _start_connect(self) -> None:
        if (
            self._stopped
            or not self.auto_connect
            or self.connected
            or (self._connect_task and not self._connect_task.done())
        ):
            return
        self._connect_task = self.hass.async_create_background_task(
            self._connect(), "airbike_connect"
        )

    async def _connect(self) -> None:
        self._last_attempt = time.monotonic()
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            return
        token = object()

        def on_disconnect(_client: Any) -> None:
            self.hass.loop.call_soon_threadsafe(self._handle_disconnect, token)

        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self.name,
                disconnected_callback=on_disconnect,
                max_attempts=3,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("AirBike connect failed: %s", err)
            return
        if not client.is_connected:
            return
        self.client = client
        self._token = token
        self.connected = True
        self.state = "connected"
        self._code = 0
        self._first_packet = True
        for uuid in NOTIFY_CHARS:
            if self._token is not token:
                _LOGGER.debug("AirBike dropped while subscribing")
                return
            try:
                await client.start_notify(uuid, partial(self._on_notify, token, uuid))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("AirBike notify %s failed: %s", uuid[4:8], err)
        details = getattr(device, "details", None)
        _LOGGER.info(
            "AirBike connected via %s",
            details.get("source") if isinstance(details, dict) else device,
        )
        self._update()

    @callback
    def _handle_disconnect(self, token: object) -> None:
        if token is not self._token:
            return  # an older connection, or a failed attempt
        self._token = None
        self.client = None
        self.connected = False
        self._code = 0
        self.state = "off"
        self.live = self._zero_live()
        if self._ride:
            self._wait_for_resume()
            self._save(now=True)
        _LOGGER.info("AirBike disconnected")
        self._update()

    # ride kept open across a drop ----------------------------------------
    @callback
    def _wait_for_resume(self) -> None:
        self._awaiting_resume = True
        self._cancel_resume_timer()
        self._unsub_resume = async_call_later(self.hass, RESUME_SECONDS, self._resume_timeout)

    @callback
    def _cancel_resume_timer(self) -> None:
        if self._unsub_resume:
            self._unsub_resume()
            self._unsub_resume = None

    @callback
    def _resume_timeout(self, _now: datetime) -> None:
        self._unsub_resume = None
        self._end_open_ride()
        self._update()

    @callback
    def _end_open_ride(self) -> None:
        self._cancel_resume_timer()
        self._awaiting_resume = False
        self._finish_ride("disconnected")

    # data ----------------------------------------------------------------
    def _on_notify(self, token: object, uuid: str, _char: Any, data: bytearray) -> None:
        if token is not self._token:
            return
        _LOGGER.debug("notify %s %s", uuid[4:8], bytes(data).hex())
        if uuid == CHAR_STATE and data:
            code = data[0]
            self._code = code
            self.state = STATE_NAMES.get(code, f"0x{code:02x}")
            if self._awaiting_resume:
                pass  # the next data packet tells whether this is still the same ride
            elif code == 0x80:
                self._finish_ride("finished")
            elif code == 0x01 and self._ride and self._ride["elapsed"] > 0:
                self._finish_ride("reset")
        elif uuid == CHAR_MODE and data:
            self.mode = bytes(data).decode("ascii", "ignore").strip("\x00 ") or None
        elif (
            uuid == CHAR_DATA
            and len(data) >= 16
            and (data[0] & 0x7F) == 0x73
            and data[1] == 0x58
            and len(data) >= (18 if data[0] & 0x80 else 16)
        ):
            self._on_data(bytes(data))
        else:
            return
        self._update()

    def _on_data(self, b: bytes) -> None:
        le = lambda s: int.from_bytes(s, "little")  # noqa: E731
        elapsed = le(b[3:5])
        # programmes (e.g. TIME MODE) set bit 7 of byte 0 and insert a 2-byte
        # countdown (seconds remaining) after elapsed time
        o = 2 if b[0] & 0x80 else 0
        live = {
            "elapsed": elapsed,
            "remaining": le(b[5:7]) if o else None,
            "speed": le(b[5 + o : 7 + o]) / 100,
            "cadence": le(b[7 + o : 9 + o]) / 10,
            "distance": le(b[9 + o : 12 + o]),
            "calories": le(b[12 + o : 14 + o]),
            "power": le(b[14 + o : 16 + o]),
        }
        packet = (elapsed, live["distance"], live["calories"])
        same = self._same_ride(packet)
        # running totals: the console counters restart at 0 with each ride
        base = self._prev if same else (0, 0, 0)
        self.totals["distance_km"] += max(packet[1] - base[1], 0) / 1000
        self.totals["kcal"] += max(packet[2] - base[2], 0)
        self._prev = packet
        self._seen_at = dt_util.utcnow()
        self._first_packet = False

        resumed, self._awaiting_resume = self._awaiting_resume, False
        self._cancel_resume_timer()
        if not same:
            self._finish_ride("disconnected" if resumed else "reset")
            self._done_elapsed = None
        if elapsed == 0:
            self._done_elapsed = None
        elif self._ride is None and (self._code == 0x80 or elapsed == self._done_elapsed):
            pass  # finished ride being repeated by the console; not a new ride
        elif elapsed > 0:
            if self._ride is None:
                now = dt_util.now()
                self._ride = {"start": now - timedelta(seconds=elapsed), "elapsed": 0,
                              "speed": [], "cadence": [], "power": []}
            if elapsed != self._ride["elapsed"]:
                for k in SAMPLES:
                    self._ride[k].append(live[k])
            self._ride.update(elapsed=elapsed, distance=live["distance"],
                              calories=live["calories"])
        self.live = live
        if resumed and self._code == 0x80:
            self._finish_ride("finished")  # the ride ended during the drop
        if self._ride:
            self._save()

    def _same_ride(self, packet: tuple[int, int, int]) -> bool:
        """Whether this packet belongs to the ride the previous packet came from."""
        if packet == self._prev:
            return True
        if packet[0] < self._prev[0]:
            return False
        if not self._first_packet or self._seen_at is None:
            return True
        # after a gap: a ride that began after we last heard from the bike is new
        began = dt_util.utcnow() - timedelta(seconds=packet[0])
        return (
            packet[1] >= self._prev[1]
            and packet[2] >= self._prev[2]
            and began <= self._seen_at + timedelta(seconds=5)
        )

    @callback
    def _finish_ride(self, reason: str) -> None:
        ride, self._ride = self._ride, None
        if not ride or ride["elapsed"] <= 0:
            return
        self._done_elapsed = ride["elapsed"]
        avg = lambda v: round(sum(v) / len(v), 1) if v else 0  # noqa: E731
        end = ride["start"] + timedelta(seconds=ride["elapsed"])
        self.last_ride = {
            "start": ride["start"].isoformat(timespec="seconds"),
            "end": end.isoformat(timespec="seconds"),
            "duration_s": ride["elapsed"],
            "duration_min": round(ride["elapsed"] / 60, 1),
            "distance_km": round(ride.get("distance", 0) / 1000, 2),
            "kcal": ride.get("calories", 0),
            "avg_power": avg(ride["power"]),
            "max_power": _held_max(ride["power"]),
            "avg_speed": avg(ride["speed"]),
            "max_speed": _held_max(ride["speed"]),
            "avg_cadence": avg(ride["cadence"]),
            "max_cadence": _held_max(ride["cadence"]),
            "mode": self.mode,
            "reason": reason,
        }
        _LOGGER.info("AirBike ride finished: %s", self.last_ride)
        self.hass.bus.async_fire(EVENT_RIDE_FINISHED, dict(self.last_ride))
        self._save(now=True)
