#!/usr/bin/env python3
#
# tests/test_shipped_catalog.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Full PDF catalog, scalar write coverage and variable-length writes."""
import json
from pathlib import Path

import pytest
from gillbates_rct_protocol.catalog import shipped_registry_path
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.frames import encode_frame
from gillbates_rct_protocol.types import Command

from app.core.errors import WriteRejected
from app.security.allowlist import Allowlist
from app.transport.types import make_frame

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_catalog_covers_protocol_and_scalar_writes():
    catalog = RegistryCatalog.from_file(shipped_registry_path())
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    assert len(catalog.entries()) == 894
    assert len(allowed) == 848  # 45 logger history queries are read-only, not writable
    for entry in catalog.entries():
        if not entry.writable:
            assert entry.name == 'net_slave_data' or entry.response_type is not None
            continue
        sample = {'t_string': 'new name', 't_bool': True}.get(entry.data_type.value, 0)
        allowed.check(entry.name, sample, action=entry.is_action)
    for name, value in [('display_struct_brightness', 255), ('android_description', 'Plant Ä'), ('pas_period', 0)]:
        allowed.check(name, value, action=False)
    allowed.check('com_service', 18, action=True)
    with pytest.raises(WriteRejected):
        allowed.check('com_service', 21, action=True)
    with pytest.raises(WriteRejected):
        allowed.check('android_description', 'a\x00b', action=False)
    with pytest.raises(WriteRejected):
        allowed.check('display_struct_brightness', 256, action=False)


def test_destructive_com_service_actions_are_not_writable_by_default():
    """Security policy: a labeled catalog action is not automatically a safe shipped default.

    The two erase actions must stay denied unless an operator adds them to an own allowlist file.
    """
    catalog = RegistryCatalog.from_file(shipped_registry_path())
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    allowed.check('com_service', 18, action=True)  # a non-destructive action stays writable
    for code, label in [(6, 'erase_parameters_flash'), (11, 'erase_datalog')]:
        try:
            allowed.check('com_service', code, action=True)
        except WriteRejected:
            continue
        pytest.fail(
            f"security policy violated: destructive com_service code {code} ({label}) is writable in the "
            "shipped default allowlist; it must only become writable through an explicit operator allowlist"
        )
    with pytest.raises(WriteRejected):
        allowed.check('com_service', 21, action=True)  # outside the labeled catalog range


@pytest.mark.parametrize('network_id,short_limit', [(None,251), (42,247)])
def test_string_write_switches_to_long_frame(network_id, short_limit):
    for size in (short_limit, short_limit + 1, 1024):
        frame = make_frame(network_id, Command.WRITE, 0xEBC62737, b'a' * size)
        expected = Command.WRITE if size <= short_limit else Command.LONG_WRITE
        assert int(frame.command) == int(expected) | (0x40 if network_id else 0)
        assert encode_frame(frame)


@pytest.mark.parametrize('device_id', ['main', 'slave1'])
async def test_long_string_write_accepts_nul_padded_readback(device_id):
    from tests.api_helpers import WRITE_TOKEN, make_settings, running_app

    settings = make_settings(
        object_registry_path=shipped_registry_path(),
        write_allowlist_path=ROOT / "app/security/default_write_allowlist.json",
        enable_write_support=True,
    )
    value = 'Plant Ä ' * 40
    async with running_app(settings) as h:
        def behavior(frame):
            if frame.object_id == 0xEBC62737 and frame.command in (Command.LONG_WRITE, Command.LONG_WRITE_M):
                h.net.payloads[frame.object_id] = frame.payload + b'\x00\x00'
            return 'respond'
        h.net.behavior = behavior
        response = await h.client.put(
            f'/api/v1/devices/{device_id}/metrics/android_description',
            json={'value': value}, headers={'Authorization': f'Bearer {WRITE_TOKEN}'},
        )
        assert response.status_code == 200, response.text
        assert response.json()['readback_value'] == value


@pytest.mark.parametrize('name,object_id,value,expected', [
    ('power_mng_soc_strategy', 0xF168B748, 2, '02'),
    ('power_mng_soc_target_set', 0xD1DFC969, 0.5, '3f000000'),
    ('power_mng_battery_power_extern', 0xBD008E29, -6000.0, 'c5bb8000'),
    ('power_mng_soc_min', 0xCE266F0F, 0.5, '3f000000'),
    ('power_mng_soc_max', 0x97997C93, 0.5, '3f000000'),
    ('power_mng_soc_charge_power', 0x1D2994EA, 100.0, '42c80000'),
    ('power_mng_soc_charge', 0xBD3A23C3, 0.5, '3f000000'),
    ('p_rec_lim_1', 0x54829753, 6000.0, '45bb8000'),
    ('power_mng_use_grid_power_enable', 0x36A9E9A6, True, '01'),
    ('buf_v_control_power_reduction', 0xFE1AA500, 0.5, '3f000000'),
])
def test_writesupport_reference_parameters(name, object_id, value, expected):
    """Wire samples independently checked against the reference's pinned rctclient 0.0.3."""
    from gillbates_rct_protocol.values import decode_value, encode_value

    catalog = RegistryCatalog.from_file(shipped_registry_path())
    entry = catalog.object_entry(name)
    assert entry.object_id == object_id
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    allowed.check(name, value, action=False)
    wire = encode_value(entry.data_type, value, byte_width=entry.byte_width)
    assert wire.hex() == expected
    assert decode_value(entry.data_type, wire, byte_width=entry.byte_width) == value


def test_all_shipped_enums_use_reference_byte_width():
    catalog = RegistryCatalog.from_file(shipped_registry_path())
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    enums = [e for e in catalog.entries() if e.data_type.value == 't_enum']
    assert len(enums) == 15
    for entry in enums:
        assert entry.byte_width == 1
        with pytest.raises(WriteRejected):
            allowed.check(entry.name, 256, action=entry.is_action)


def test_day_eload_logger_has_separate_request_and_response_contract():
    from gillbates_rct_protocol.types import DataType

    from app.core.errors import UnknownMetric

    catalog = RegistryCatalog.from_file(shipped_registry_path())
    entry = catalog.object_entry("logger_day_eload_log_ts")
    assert (entry.data_type, entry.reply_type) == (DataType.INT32, DataType.TIMESERIES)
    assert not entry.writable and entry.is_compound
    # A normal object replies in its request type.
    assert catalog.object_entry("energy_e_load_total").reply_type is DataType.FLOAT
    # The scalar metric surface does not know the compound object.
    assert not catalog.exists("logger_day_eload_log_ts")
    assert "logger_day_eload_log_ts" not in catalog.names()
    with pytest.raises(UnknownMetric):
        catalog.describe("logger_day_eload_log_ts")


def test_custom_allowlist_with_a_history_series_fails_closed_and_names_the_metric(tmp_path):
    from app.core.errors import ConfigError

    catalog = RegistryCatalog.from_file(shipped_registry_path())
    custom = tmp_path / "write_allowlist.json"
    custom.write_text(
        json.dumps({"version": 1, "entries": [
            {"name": "logger_day_eload_log_ts", "data_type": "t_int32", "minimum": 0, "maximum": 2**31 - 1}
        ]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as excinfo:
        Allowlist.load(custom, catalog)
    assert excinfo.value.code == "invalid_write_allowlist"
    detail = str(excinfo.value.context["detail"])
    assert "logger_day_eload_log_ts" in detail
    assert "read-only history series" in detail and "remove it from the allowlist" in detail


def test_error_log_time_stamp_is_a_read_only_event_table_off_the_write_surface():
    from gillbates_rct_protocol.types import DataType

    from app.core.errors import UnknownMetric

    catalog = RegistryCatalog.from_file(shipped_registry_path())
    entry = catalog.object_entry("logger_error_log_time_stamp")
    # Request timestamp is t_int32, the reply is a response-only compound event table (not decoded).
    assert (entry.data_type, entry.reply_type) == (DataType.INT32, DataType.EVENT_TABLE)
    assert not entry.writable and entry.is_compound
    # It stays off the scalar metric surface, exactly like the TIMESERIES loggers.
    assert not catalog.exists("logger_error_log_time_stamp")
    assert "logger_error_log_time_stamp" not in catalog.names()
    with pytest.raises(UnknownMetric):
        catalog.describe("logger_error_log_time_stamp")
    # And it is no longer an approved write target.
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    assert allowed.entry("logger_error_log_time_stamp") is None
