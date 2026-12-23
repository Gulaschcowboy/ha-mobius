"""What this fork adds to upstream: attribute tables kept across restarts,
moving to a gateway through which the tank's devices can be polled, and the
values Nero pumps report differently."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mobius import Model, PrimitiveType
from mobius.relay import RelayedMobiusDevice

from custom_components.mobius import attribute_store
from custom_components.mobius.const import (
    BATCH_FAILURE_THRESHOLD, DOMAIN, GATEWAY_FAILURE_THRESHOLD, UNPOLLABLE_VIA_GATEWAY_POLLS,
)
from custom_components.mobius.coordinator import MobiusDeviceCoordinator, _celsius, _fetch_all
from custom_components.mobius.gateway_registry import GatewayRegistry

from tests.test_coordinator import _make_fake_pump_device

PAN_ID = 0x1BE1
GOOD_POLL = {"model_raw": 1, "serial": "radion"}


@pytest.fixture
async def tank(hass):
    """nero is the gateway; vectra has the best RSSI of the others."""
    registry = GatewayRegistry(hass, MagicMock(), election_settle_seconds=0)
    for serial, rssi in (("nero", -40), ("vectra", -50), ("versa", -60), ("radion", -70)):
        await registry.join(PAN_ID, serial, rssi=rssi)
    group = registry.group(PAN_ID)
    assert group.gateway_serial == "nero"
    return registry, group


def _forget_loaded_tables(hass):
    """What a restart does to the tables in memory."""
    hass.data[DOMAIN].pop("attribute_tables")


async def _unpollable(registry, group, serial):
    return await registry.record_unpollable_via_gateway(PAN_ID, serial, group.generation)


async def test_moves_to_an_untried_gateway(tank):
    registry, group = tank
    assert await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"


async def test_settles_on_the_gateway_that_covers_the_most_members(tank):
    registry, group = tank
    group.unpollable_via = {
        "nero": {"versa"}, "vectra": {"radion"}, "versa": {"nero", "vectra"}, "radion": {"nero", "vectra"},
    }
    assert await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"
    # vectra fails one member, no other fails fewer: it stays.
    generation = group.generation
    assert not await _unpollable(registry, group, "radion")
    assert group.gateway_serial == "vectra"
    assert group.generation == generation


async def test_a_success_clears_the_record(tank):
    registry, group = tank
    group.unpollable_via = {"nero": {"radion"}}
    registry.record_relay_success(PAN_ID, "radion")
    assert group.unpollable_via["nero"] == set()


async def test_a_stale_report_is_ignored(tank):
    registry, group = tank
    assert not await registry.record_unpollable_via_gateway(PAN_ID, "radion", group.generation - 1)
    assert group.gateway_serial == "nero"
    assert not group.unpollable_via


async def test_a_member_that_failed_as_gateway_is_chosen_last(tank):
    registry, group = tank
    await _unpollable(registry, group, "radion")
    for _ in range(GATEWAY_FAILURE_THRESHOLD):
        await registry.record_gateway_failure(PAN_ID, group.generation)
    assert group.failed_as_gateway == {"vectra"}
    # versa is untried; nero fails radion.
    assert group.gateway_serial == "versa"
    registry.record_gateway_success(PAN_ID)
    assert group.failed_as_gateway == {"vectra"}


async def _poll(hass, registry, group, coordinator, times, probe=None, **fetch_all):
    with patch("custom_components.mobius.coordinator._fetch_all", AsyncMock(**fetch_all)) as fetch, \
            patch.object(MobiusDeviceCoordinator, "async_get_connected_device", AsyncMock()), \
            patch.object(MobiusDeviceCoordinator, "_resolve_own_mesh_peer", AsyncMock()), \
            patch.object(RelayedMobiusDevice, "get_attribute", probe or AsyncMock(return_value=[b"\x01"])):
        for _ in range(times):
            group.gateway_connection = MagicMock(
                is_connected=True, ensure_connected=AsyncMock(), disconnect=AsyncMock(),
            )
            await coordinator.async_refresh()
    return fetch


def _coordinator(hass, registry, serial="radion"):
    return MobiusDeviceCoordinator(hass, MagicMock(), registry, serial, PAN_ID)


async def test_unreadable_attribute_table_moves_the_gateway(hass, tank):
    """The lights after a restart: small reads work through the gateway, the
    attribute table times out every time."""
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    error = IOError("already timed out earlier this poll cycle")

    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS - 1, side_effect=error)
    assert group.gateway_serial == "nero"
    await _poll(hass, registry, group, coordinator, 1, side_effect=error)
    assert group.gateway_serial == "vectra"
    assert group.members["radion"].consecutive_relay_failures == 0


async def test_an_empty_poll_counts_as_failed(hass, tank):
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    empty = ({"model_raw": None, "serial": None}, None, True, None, None)
    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS, return_value=empty)
    assert not coordinator.last_update_success
    assert group.gateway_serial == "vectra"


async def test_failing_batches_disable_batching_before_the_gateway_moves(hass, tank):
    registry, group = tank
    coordinator = _coordinator(hass, registry)
    coordinator._supported_attribute_ids = {1}

    fetch = await _poll(hass, registry, group, coordinator, BATCH_FAILURE_THRESHOLD + 1, side_effect=IOError("x"))
    assert [c.kwargs["batch_disabled"] for c in fetch.await_args_list] == [False] * BATCH_FAILURE_THRESHOLD + [True]
    assert group.gateway_serial == "nero"
    await _poll(hass, registry, group, coordinator, UNPOLLABLE_VIA_GATEWAY_POLLS - 1, side_effect=IOError("x"))
    assert group.gateway_serial == "vectra"


async def test_attribute_table_is_kept_across_restarts(hass, tank, hass_storage):
    registry, group = tank
    first = _coordinator(hass, registry)

    async def read_table(*_args, **kwargs):
        kwargs["configuration_cache"].supported_attributes_crc = 0x1234
        return GOOD_POLL, {1, 2}, True, None, None

    await _poll(hass, registry, group, first, 1, side_effect=read_table)
    assert first.last_update_success
    await hass.async_stop(force=True)  # writes delayed saves
    assert hass_storage[attribute_store.STORAGE_KEY]["data"] == {"radion": {"ids": [1, 2], "crc": 0x1234}}

    _forget_loaded_tables(hass)
    second = _coordinator(hass, registry)
    fetch = await _poll(hass, registry, group, second, 1, return_value=(GOOD_POLL, {1, 2}, True, None, None))
    assert fetch.await_args.kwargs["cached_supported_attribute_ids"] == {1, 2}
    # The poll compares the device's checksum with this one.
    assert second.configuration_cache.supported_attributes_crc == 0x1234


async def test_a_changed_table_is_dropped(hass, tank):
    registry, group = tank
    await attribute_store.async_set(hass, "radion", {1, 2}, 0x1234)
    coordinator = _coordinator(hass, registry)
    # _fetch_all() returns None for a table the poll found changed.
    await _poll(hass, registry, group, coordinator, 1, return_value=(GOOD_POLL, None, True, None, None))
    assert await attribute_store.async_get(hass, "radion") == (None, None)


@pytest.mark.parametrize(("model", "raw", "expected"), [
    (Model.Nero5, 487, 48.7),
    (Model.Nero5, 48.7, 48.7),  # already converted by python-mobius
    (Model.VectraS2, 44, 44),
    (None, 487, 487),
])
def test_nero_temperatures_are_tenths_of_a_degree(model, raw, expected):
    assert _celsius(model, raw) == expected


@pytest.mark.parametrize(("model", "expected"), [(Model.Nero5, None), (Model.VectraS2, 1)])
async def test_nero_motor_power_is_left_out(model, expected):
    """A Nero 5 reports 1 at any speed."""
    device = _make_fake_pump_device()
    poll = device.get_full_poll_batch.return_value
    poll.model = model
    poll.primitive = PrimitiveType.PumpV1
    poll.pump_telemetry = {"speed_percent": 80.0, "motor_power_watts": 1}

    info, *_ = await _fetch_all(device, cached_supported_attribute_ids={1})

    assert info["telemetry"] == {"speed_percent": 80.0, "motor_power_watts": expected}
