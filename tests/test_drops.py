"""Simulated rides with Bluetooth drops, reloads and restarts."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from homeassistant.util import dt as dt_util

from custom_components.assault_airbike.const import (
    CHAR_DATA,
    CHAR_STATE,
    DOMAIN,
    EVENT_RIDE_FINISHED,
)

ADDR = "AA:BB:CC:DD:EE:FF"
BIKE = "custom_components.assault_airbike.bike"


class FakeClient:
    def __init__(self, on_disconnect):
        self.cbs, self.is_connected, self._off = {}, True, on_disconnect

    async def start_notify(self, uuid, cb):
        self.cbs[uuid] = cb

    async def disconnect(self):
        self.drop()

    def drop(self):
        if self.is_connected:
            self.is_connected = False
            self._off(self)

    def state(self, code):
        self.cbs[CHAR_STATE](None, bytearray([code]))

    def data(self, elapsed, dist, kcal, power=150):
        le = lambda v, n: v.to_bytes(n, "little")
        self.cbs[CHAR_DATA](None, bytearray(
            b"\xf3\x58\x12" + le(elapsed, 2) + le(max(1800 - elapsed, 0), 2) + le(3000, 2)
            + le(500, 2) + le(dist, 3) + le(kcal, 2) + le(power, 2)))


class Rig:
    def __init__(self, hass, freezer):
        self.hass, self.freezer = hass, freezer
        self.clients, self.gate, self.advert = [], None, None
        self.present = True
        self.events = async_capture_events(hass, EVENT_RIDE_FINISHED)

    async def establish(self, cls, device, name, disconnected_callback, max_attempts):
        if self.gate:
            await self.gate.wait()
        c = FakeClient(disconnected_callback)
        self.clients.append(c)
        return c

    def register(self, hass, cb, matcher, mode):
        self.advert = cb
        return lambda: None

    @property
    def c(self):
        return self.clients[-1]

    async def settle(self):
        for _ in range(3):
            await self.hass.async_block_till_done(wait_background_tasks=self.gate is None)

    async def tick(self, seconds):
        self.freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(self.hass, dt_util.utcnow())
        await self.settle()

    async def ride(self, start, end, step=30):
        """Pedal: 8.36 m and 0.12 kcal a second, like a real ride."""
        for e in range(start, end + 1, step):
            await self.tick(step)
            self.c.data(e, int(e * 8.36), int(e * 0.12))
        await self.settle()

    async def press_button(self):
        with patch(f"{BIKE}.RETRY_SECONDS", -1):
            self.advert(None, None)
        await self.settle()

    def n(self, key):
        return float(self.hass.states.get(f"sensor.airbike_{key}").state)


@pytest.fixture
async def rig(hass, freezer):
    rig = Rig(hass, freezer)
    hass.config.components.add("bluetooth_adapters")
    entry = MockConfigEntry(domain=DOMAIN, title="AirBike", data={"address": ADDR}, unique_id=ADDR)
    entry.add_to_hass(hass)
    with (
        patch(f"{BIKE}.establish_connection", rig.establish),
        patch(f"{BIKE}.bluetooth.async_register_callback", rig.register),
        patch(f"{BIKE}.bluetooth.async_address_present", lambda *a, **k: rig.present),
        patch(f"{BIKE}.bluetooth.async_ble_device_from_address",
              lambda *a, **k: SimpleNamespace(details={"source": "test"})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await rig.settle()
        rig.entry = entry
        yield rig
        await hass.config_entries.async_unload(entry.entry_id)


async def reload(rig):
    assert await rig.hass.config_entries.async_reload(rig.entry.entry_id)
    await rig.settle()


def check_full(rig, km=15.05, kcal=216):
    assert len(rig.events) == 1
    d = rig.events[0].data
    assert (d["duration_s"], d["distance_km"], d["kcal"]) == (1800, km, kcal)
    assert d["reason"] == "finished"
    assert rig.n("total_distance") == pytest.approx(15.048)
    assert rig.n("total_calories") == 216
    assert rig.n("last_ride_duration") == 30


async def finish(rig):
    rig.c.state(0x80)
    for _ in range(5):  # the console repeats its final packet and state
        await rig.tick(1)
        rig.c.data(1800, 15048, 216)
        rig.c.state(0x80)
    await rig.settle()


async def test_plain_ride(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1800)
    await finish(rig)
    check_full(rig)
    rig.c.state(0x01)
    rig.c.data(0, 0, 0)
    await rig.tick(700)
    check_full(rig)


async def test_drop_and_reconnect_is_one_ride(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1320)
    rig.c.drop()
    await rig.settle()
    assert rig.events == []
    assert rig.hass.states.get("sensor.airbike_state").state == "off"
    await rig.tick(140)
    await rig.press_button()
    rig.c.state(0x0A)
    await rig.ride(1500, 1800)
    await finish(rig)
    check_full(rig)


async def test_todays_ride_with_two_reloads(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1320)
    rig.present = False
    rig.c.drop()
    await rig.settle()
    await reload(rig)
    await rig.tick(60)
    await reload(rig)
    await rig.tick(80)
    await rig.press_button()
    rig.c.state(0x0A)
    await rig.ride(1500, 1800)
    await finish(rig)
    check_full(rig)


async def test_reload_during_connection_attempt_leaves_no_old_copy(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1320)
    rig.c.drop()
    await rig.settle()
    n = len(rig.clients)
    rig.gate = asyncio.Event()
    await rig.press_button()
    gate, rig.gate = rig.gate, None
    await reload(rig)
    gate.set()
    await rig.settle()
    assert len(rig.clients) == n + 1  # only the new copy connected
    rig.c.state(0x0A)
    await rig.ride(1380, 1800)
    await finish(rig)
    check_full(rig)


async def test_bike_never_comes_back(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 600)
    rig.c.drop()
    await rig.settle()
    await rig.tick(590)
    assert rig.events == []
    await rig.tick(20)
    assert len(rig.events) == 1
    assert rig.events[0].data["duration_s"] == 600
    assert rig.events[0].data["reason"] == "disconnected"
    assert rig.n("total_calories") == 72


async def test_ride_ends_during_the_drop(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1680)
    rig.c.drop()
    await rig.settle()
    await rig.tick(200)
    await rig.press_button()
    await finish(rig)
    check_full(rig)


@pytest.mark.parametrize("ready_first", [True, False])
async def test_console_reset_during_the_drop(rig, ready_first):
    rig.c.state(0x0A)
    await rig.ride(30, 600)
    rig.c.drop()
    await rig.settle()
    await rig.tick(60)
    await rig.press_button()
    if ready_first:
        rig.c.state(0x01)
        assert rig.events == []
        rig.c.data(0, 0, 0)
        rig.c.state(0x0A)
    await rig.ride(30, 300)
    assert len(rig.events) == 1
    assert rig.events[0].data["duration_s"] == 600
    rig.c.state(0x80)
    await rig.settle()
    assert [e.data["duration_s"] for e in rig.events] == [600, 300]
    assert rig.n("total_calories") == 72 + 36


async def test_two_drops(rig):
    rig.c.state(0x0A)
    for a, b in ((30, 600), (660, 1200), (1260, 1800)):
        if a > 30:
            rig.c.drop()
            await rig.settle()
            await rig.tick(30)
            await rig.press_button()
            rig.c.state(0x0A)
        await rig.ride(a, b)
    await finish(rig)
    check_full(rig)


async def test_final_packet_repeated_after_reconnect_next_day(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 1800)
    await finish(rig)
    rig.c.drop()
    await rig.tick(20 * 3600)
    await rig.press_button()
    await finish(rig)
    check_full(rig)


async def test_connecting_halfway_through_a_later_ride(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 600)
    rig.c.state(0x80)
    rig.c.drop()
    await rig.tick(24 * 3600)
    await rig.press_button()
    rig.c.state(0x0A)
    await rig.ride(900, 1200)
    rig.c.state(0x80)
    await rig.settle()
    assert [e.data["duration_s"] for e in rig.events] == [600, 1200]
    assert rig.n("total_calories") == 72 + 144


async def test_auto_connect_off_ends_the_ride(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 600)
    await rig.hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.airbike_auto_connect"}, blocking=True)
    await rig.settle()
    assert len(rig.events) == 1
    await rig.press_button()
    assert len(rig.clients) == 1


async def test_set_total(rig):
    rig.c.state(0x0A)
    await rig.ride(30, 600)
    for key, v in (("total_calories", 50), ("total_distance", 3.5)):
        await rig.hass.services.async_call(
            DOMAIN, "set_total", {"entity_id": f"sensor.airbike_{key}", "value": v}, blocking=True)
        assert rig.n(key) == v
    await reload(rig)
    assert rig.n("total_calories") == 50
    assert rig.n("total_distance") == 3.5
    with pytest.raises(Exception, match="not a lifetime total"):
        await rig.hass.services.async_call(
            DOMAIN, "set_total", {"entity_id": "sensor.airbike_power", "value": 1}, blocking=True)
