#!/usr/bin/env python3
#
# tests/test_config_validation.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Startup aborts of the configuration contract (Requirement 22)."""

import re
from ipaddress import ip_address, ip_network

import pytest
from hypothesis import given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from pydantic import ValidationError

import app.config as config_module
from app.config import (
    _REMOVED_ENV_NAMES,
    _SECURITY_RELEVANT_ENV_NAMES,
    OPERATOR_FIELDS,
    InboundPushMode,
    Settings,
    TransportMode,
    format_validation_error,
    load_settings,
    warn_ignored_settings,
)
from app.errors import ConfigError
from app.history.gates import (
    GateId,
    GateState,
    GateStore,
    check_gate_dependencies,
    open_gate_store,
)
from app.history.ledger import MIGRATIONS, LedgerDb
from app.limits import MAX_POWER_W

TOKEN = "t" * 40


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(
        tmp_path
    )  # no stray settings.env; conftest already cleared the process env


def _fail(monkeypatch: pytest.MonkeyPatch, **env: str) -> str:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError) as info:
        load_settings()
    return str(info.value.context["detail"])


def _fail_init(**kwargs: object) -> str:
    """Tuning values are not readable from the environment, so cross-checks are driven by kwargs."""
    with pytest.raises(ValidationError) as info:
        Settings(devices="wr1=10.0.0.5:8899", **kwargs)
    return format_validation_error(info.value)


def test_tuning_variables_are_not_read_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("CACHE_TTL_SECONDS", "1")
    monkeypatch.setenv("READ_RETRIES", "9")
    settings = load_settings()
    assert settings.cache_ttl_seconds == 10 and settings.read_retries == 4


def test_valid_defaults_load() -> None:
    settings = load_settings()
    assert settings.bind_port == 8000
    assert (
        settings.auth_required is True
        and settings.devices == []
        and settings.enable_write_support is False
    )
    assert settings.behind_reverse_proxy is False
    assert settings.allow_non_loopback_bind is False
    assert settings.docs_public is False
    assert settings.dispatch_live_charge_limit_max_age_seconds == 5.0


def test_device_host_casing_cannot_bypass_duplicate_endpoint_check() -> None:
    with pytest.raises(ValidationError, match="duplicate physical device keys"):
        Settings(
            _env_file=None,
            devices="first=Inverter.Local:8899,second=inverter.local:8899",
        )


@pytest.mark.parametrize("value", [0.9, 15.1])
def test_live_charge_limit_freshness_rejects_out_of_range_values(value: float) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, dispatch_live_charge_limit_max_age_seconds=value)


@pytest.mark.parametrize("value", [1.0, 15.0])
def test_live_charge_limit_freshness_accepts_boundary_values(value: float) -> None:
    settings = Settings(
        _env_file=None, dispatch_live_charge_limit_max_age_seconds=value
    )
    assert settings.dispatch_live_charge_limit_max_age_seconds == value


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False)])
def test_docs_public_is_read_from_dotenv_and_environment(
    monkeypatch, tmp_path, caplog, raw, expected
) -> None:
    env_file = tmp_path / "docs.env"
    env_file.write_text(f"DOCS_PUBLIC={raw}\n")
    with caplog.at_level("WARNING", logger="app.config"):
        assert load_settings(env_file).docs_public is expected
        monkeypatch.setenv("DOCS_PUBLIC", "false" if expected else "true")
        assert load_settings(env_file).docs_public is not expected
    assert "DOCS_PUBLIC" not in " ".join(r.getMessage() for r in caplog.records)


def test_out_of_range_names_setting_and_value(monkeypatch) -> None:
    detail = _fail(monkeypatch, BIND_PORT="80")
    assert "BIND_PORT" in detail and "1024" in detail and "80" in detail


def test_non_loopback_bind_requires_explicit_consent(monkeypatch) -> None:
    detail = _fail(monkeypatch, BIND_ADDRESS="0.0.0.0")
    assert "ALLOW_NON_LOOPBACK_BIND" in detail and "BIND_ADDRESS" in detail
    with pytest.raises(ValidationError, match="ALLOW_NON_LOOPBACK_BIND"):
        Settings(bind_address="0.0.0.0", behind_reverse_proxy=True)


def test_non_loopback_bind_with_consent_still_warns_without_proxy_mode(
    monkeypatch, caplog
) -> None:
    # Fresh warn-once state: an earlier test may already have logged this warning.
    monkeypatch.setattr(config_module, "_WARNED", set())
    monkeypatch.setenv("BIND_ADDRESS", "0.0.0.0")
    monkeypatch.setenv("ALLOW_NON_LOOPBACK_BIND", "true")
    with caplog.at_level("WARNING", logger="app.config"):
        settings = load_settings()
        # Settings are re-validated on every admin save; the same misconfiguration warns once.
        load_settings()
    assert str(settings.bind_address) == "0.0.0.0"
    assert settings.allow_non_loopback_bind is True
    warnings = [r for r in caplog.records if "behind reverse proxy' is off" in r.getMessage()]
    assert len(warnings) == 1


def test_fixed_settings_are_named_not_valued(monkeypatch, caplog) -> None:
    monkeypatch.setenv("CACHE_TTL_SECONDS", "777")
    with caplog.at_level("INFO", logger="app.config"):
        load_settings()
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "CACHE_TTL_SECONDS" in text and "777" not in text


def test_trusted_proxies_are_operator_settable(monkeypatch) -> None:
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.setenv("FORWARDED_HEADER", "X-Forwarded-For")
    settings = load_settings()
    assert [str(n) for n in settings.trusted_proxies] == ["10.0.0.0/8"]
    assert settings.forwarded_header == "X-Forwarded-For"


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False)])
def test_metrics_endpoint_switch_is_operator_settable(
    monkeypatch, caplog, raw, expected
) -> None:
    monkeypatch.setenv("ENABLE_METRICS_ENDPOINT", raw)
    with caplog.at_level("WARNING", logger="app.config"):
        settings = load_settings()
    assert settings.enable_metrics_endpoint is expected
    assert "ENABLE_METRICS_ENDPOINT" not in " ".join(
        r.getMessage() for r in caplog.records
    )


def test_metrics_endpoint_is_disabled_by_factory_default() -> None:
    # Factory default is off: a fresh install starts with the scrape endpoint disabled and the
    # operator opts in explicitly. An existing install keeps its persisted operator_settings value.
    assert load_settings().enable_metrics_endpoint is False


def test_operator_environment_precedes_dotenv(monkeypatch, tmp_path) -> None:
    env_file = tmp_path / "settings.env"
    env_file.write_text("BIND_PORT=9000\n")
    monkeypatch.setenv("BIND_PORT", "9100")
    assert load_settings(env_file).bind_port == 9100


@pytest.mark.parametrize(
    ("kwargs", "names"),
    [
        (
            {"max_metrics_per_request": 4, "max_fresh_metrics_per_request": 9},
            ("MAX_FRESH", "MAX_METRICS", "9", "4"),
        ),
        (
            {"read_retry_backoff_initial_ms": 900, "read_retry_backoff_max_ms": 100},
            ("INITIAL", "MAX_MS", "900"),
        ),
        (
            {"shutdown_periodic_reserve_seconds": 20, "shutdown_grace_seconds": 20},
            ("RESERVE", "GRACE"),
        ),
        (
            {"forwarded_header": "X-Forwarded-For"},
            ("FORWARDED_HEADER", "TRUSTED_PROXIES"),
        ),
        ({"http_workers": 2}, ("HTTP_WORKERS",)),
        ({"periodic_metrics": [f"m{i}" for i in range(65)]}, ("PERIODIC_METRICS",)),
    ],
)
def test_cross_checks_on_code_level_tuning(kwargs, names) -> None:
    detail = _fail_init(**kwargs)
    for fragment in names:
        assert fragment in detail


@pytest.mark.parametrize(
    ("devices", "fragment"),
    [
        ("a=10.0.0.5:1,a=10.0.0.6:1", "duplicate device ids"),
        ("a=10.0.0.5:1,b=10.0.0.5:1", "duplicate physical"),
        ("a=10.0.0.5:1@2", "exactly one directly attached"),
    ],
)
def test_invalid_devices_are_rejected_in_gui_settings(devices, fragment) -> None:
    with pytest.raises(ValidationError) as info:
        Settings(devices=devices)
    assert fragment in format_validation_error(info.value)


def _ignored_messages(caplog) -> dict[str, str]:
    """Join the ignored-settings records per level, so each group can be asserted on its own."""
    return {
        level: " ".join(
            r.getMessage()
            for r in caplog.records
            if r.levelname == level and "Ignored" in r.getMessage()
        )
        for level in ("WARNING", "INFO")
    }


def test_gui_only_variables_are_ignored_with_a_warning_that_names_them_only(
    monkeypatch, tmp_path, caplog
) -> None:
    env_file = tmp_path / "x.env"
    env_file.write_text("DEVICES=a=10.0.0.5:1\nENABLE_WRITE_SUPPORT=true\n")
    monkeypatch.setenv("API_TOKENS", f"{TOKEN}:read")
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    monkeypatch.setenv("BEHIND_REVERSE_PROXY", "true")
    with caplog.at_level("INFO", logger="app.config"):
        settings = load_settings(env_file)
    assert settings.devices == [] and settings.auth_required is True
    assert (
        settings.enable_write_support is False
        and settings.behind_reverse_proxy is False
    )
    messages = _ignored_messages(caplog)
    for name in (
        "API_TOKENS",
        "AUTH_REQUIRED",
        "BEHIND_REVERSE_PROXY",
        "ENABLE_WRITE_SUPPORT",
    ):
        assert name in messages["WARNING"]
    assert "DEVICES" in messages["INFO"] and "DEVICES" not in messages["WARNING"]
    whole_log = " ".join(r.getMessage() for r in caplog.records)
    assert TOKEN not in whole_log and "10.0.0.5" not in whole_log


@pytest.mark.parametrize(
    "name",
    [
        "API_TOKENS",
        "API_TOKENS_FILE",
        "AUTH_REQUIRED",
        "BEHIND_REVERSE_PROXY",
        "ENABLE_WRITE_SUPPORT",
    ],
)
def test_security_relevant_ignored_settings_stay_a_warning(
    monkeypatch, caplog, name
) -> None:
    monkeypatch.setenv(name, "false")
    with caplog.at_level("INFO", logger="app.config"):
        load_settings()
    messages = _ignored_messages(caplog)
    assert name in messages["WARNING"] and name not in messages["INFO"]
    assert "admin GUI" in messages["WARNING"] and "settings.env" in messages["WARNING"]
    assert not messages["INFO"]


def test_other_ignored_settings_are_info_only(monkeypatch, caplog) -> None:
    monkeypatch.setenv("DEVICES", "a=10.0.0.5:1")
    with caplog.at_level("INFO", logger="app.config"):
        load_settings()
    messages = _ignored_messages(caplog)
    assert "DEVICES" in messages["INFO"] and "settings.env" in messages["INFO"]
    assert not messages["WARNING"]


def test_nothing_is_logged_when_no_ignored_setting_is_set(monkeypatch, caplog) -> None:
    monkeypatch.setenv("BIND_PORT", "9123")  # operator-settable, so it is not ignored
    with caplog.at_level("INFO", logger="app.config"):
        assert load_settings().bind_port == 9123
    assert _ignored_messages(caplog) == {"WARNING": "", "INFO": ""}


def _candidate_names() -> set[str]:
    """Derived at runtime, so a new non-operator field cannot silently escape both groups."""
    return {f.upper() for f in Settings.model_fields if f not in OPERATOR_FIELDS} | set(
        _REMOVED_ENV_NAMES
    )


def test_security_relevant_names_are_real_ignored_settings() -> None:
    assert _SECURITY_RELEVANT_ENV_NAMES <= _candidate_names()


def test_both_groups_together_cover_every_ignored_setting_exactly_once(
    tmp_path, caplog
) -> None:
    candidates = _candidate_names()
    with caplog.at_level("INFO", logger="app.config"):
        warn_ignored_settings(
            tmp_path / "absent.env", environ=dict.fromkeys(candidates, "x")
        )
    groups = [
        {name.strip() for name in match.group(1).split(",")}
        for match in (
            re.search(r"settings: (.+?) - ", r.getMessage()) for r in caplog.records
        )
        if match
    ]
    assert len(groups) == 2
    assert groups[0] | groups[1] == candidates
    assert not groups[0] & groups[1]


def test_ignored_settings_never_log_their_values(monkeypatch, tmp_path, caplog) -> None:
    env_file = tmp_path / "v.env"
    env_file.write_text("DEVICES=a=10.0.0.5:1\n")
    monkeypatch.setenv("API_TOKENS", f"{TOKEN}:read")
    monkeypatch.setenv("BEHIND_REVERSE_PROXY", "unmistakable-dummy-value")
    monkeypatch.setenv("CACHE_TTL_SECONDS", "4242")
    with caplog.at_level("INFO", logger="app.config"):
        load_settings(env_file)
    whole_log = " ".join(r.getMessage() for r in caplog.records)
    for value in (TOKEN, "unmistakable-dummy-value", "4242", "10.0.0.5"):
        assert value not in whole_log


@pytest.mark.parametrize(
    "field", ["hmac_secret", "admin_secret", "influxdb_token", "questdb_password"]
)
def test_validation_error_on_a_secret_field_never_echoes_the_input(field) -> None:
    """P3-6: format_validation_error promises it never echoes a secret input. A non-string value
    for any SecretStr field must therefore name the field and its constraint but not the rejected
    value, since that value is the secret the admin tried to set."""
    sentinel = 1234567890123456789  # a non-string the SecretStr validator rejects; stands in for a secret
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None, **{field: sentinel})
    detail = format_validation_error(info.value)
    assert field.upper() in detail
    assert "rejected value" not in detail
    assert str(sentinel) not in detail


def test_validation_error_on_a_non_secret_field_still_echoes_the_input() -> None:
    """The echo guard is scoped to secret fields: an ordinary field keeps its rejected value in the
    message, so this stays a targeted redaction and not a blanket removal."""
    detail = _fail_init(bind_port=70000)
    assert "BIND_PORT" in detail and "rejected value: 70000" in detail


@pytest.mark.parametrize(
    "name",
    [
        "DISPATCH_SOC_STRATEGY_EXTERNAL_CODE",
        "DISPATCH_BATTERY_DISCHARGE_POSITIVE",
        "DISPATCH_GRID_IMPORT_POSITIVE",
    ],
)
def test_removed_dispatch_hardware_assumptions_warn_and_no_longer_exist(
    monkeypatch, caplog, name
) -> None:
    """These three were assumptions about one inverter model. They are now per-device capability
    fields, verified on the device: a value from the environment must never release hardware again,
    and an operator who still exports one has to notice that he never verified anything.
    """
    monkeypatch.setenv(name, "true")
    with caplog.at_level("INFO", logger="app.config"):
        settings = load_settings()
    assert name.lower() not in Settings.model_fields
    assert not hasattr(settings, name.lower())
    messages = _ignored_messages(caplog)
    assert name in messages["WARNING"] and name not in messages["INFO"]
    assert "true" not in messages["WARNING"]  # the name is logged, never the value


def test_engineering_ttl_cap_must_not_exceed_the_normal_cap() -> None:
    detail = _fail_init(
        dispatch_max_operation_duration_seconds=600,
        dispatch_max_operation_duration_engineering_seconds=1800,
    )
    assert "DISPATCH_MAX_OPERATION_DURATION_ENGINEERING_SECONDS" in detail
    assert "DISPATCH_MAX_OPERATION_DURATION_SECONDS" in detail
    assert (
        Settings(devices="a=h:1").dispatch_max_operation_duration_engineering_seconds
        == 1800.0
    )


def test_cache_grace_shorter_than_ttl_is_allowed() -> None:
    settings = Settings(devices="a=h:1", cache_ttl_seconds=60, cache_grace_seconds=10)
    assert settings.cache_grace_seconds == 10


@pytest.mark.parametrize(
    "field", ["dispatch_max_charge_power_w", "dispatch_max_discharge_power_w"]
)
def test_dispatch_power_settings_share_the_energy_manager_ceiling(field: str) -> None:
    settings = Settings(devices="a=h:1", **{field: MAX_POWER_W})
    assert getattr(settings, field) == MAX_POWER_W
    with pytest.raises(ValidationError):
        Settings(devices="a=h:1", **{field: MAX_POWER_W + 0.01})


def test_effective_config_hides_token_values() -> None:
    assert TOKEN not in str(load_settings().effective())


def test_endpoint_id_is_the_direct_device_id_without_address() -> None:
    settings = Settings(devices="b=10.0.0.5:1@2,a=10.0.0.5:1")
    assert list(settings.endpoints.values()) == ["a"]


def test_structured_device_entry_strips_ipv6_brackets_like_the_text_parser() -> None:
    """A DeviceEntry built directly from structured data must canonicalize the host
    the same way the text parser already does, so the transport never receives bracket syntax.
    """
    from app.config import DeviceEntry

    entry = DeviceEntry(device_id="a", host="[2001:db8::1]", port=8899)
    assert entry.host == "2001:db8::1"
    settings = Settings(devices="a=[2001:db8::1]:8899")
    assert settings.devices[0].host == "2001:db8::1"


def test_host_check_normalizes_surrounding_but_rejects_internal_whitespace() -> None:
    """P3-1: strip_ipv6_brackets() deliberately trims surrounding whitespace (the forwarded-header
    parser depends on it), so the host validator accepts " example.org " and canonicalizes it,
    while internal whitespace stays a rejected value — and the error message no longer claims that
    surrounding whitespace is rejected.
    """
    from app.config import DeviceEntry

    entry = DeviceEntry(device_id="a", host="  example.org  ", port=8899)
    assert entry.host == "example.org"

    with pytest.raises(ValidationError, match="internal whitespace"):
        DeviceEntry(device_id="a", host="exa mple.org", port=8899)


def test_strip_ipv6_brackets_contract_matches_its_behavior() -> None:
    """P3-1/CheckComments: the shared helper's documented contract (trim surrounding whitespace and
    the IPv6 bracket wrapper, leave internal whitespace to the caller) matches what it does.
    """
    from app.hostnames import strip_ipv6_brackets

    assert strip_ipv6_brackets("  [2001:db8::1]  ") == "2001:db8::1"
    assert strip_ipv6_brackets("  example.org  ") == "example.org"
    assert (
        strip_ipv6_brackets("a b") == "a b"
    )  # internal whitespace is left for the caller


# --- Inbound push gateway configuration (Requirements 1, 2, 5, 9, 10, 16, 24) ---


def test_inbound_defaults() -> None:
    settings = load_settings()
    assert settings.transport_mode is TransportMode.OUTBOUND
    assert settings.inbound_port == 8899
    assert str(settings.inbound_bind_address) == "0.0.0.0"
    assert settings.inbound_allowed_peers == []
    assert settings.inbound_push_mode is InboundPushMode.RECEIVE_ONLY
    assert not settings.inbound_pas_period_write
    assert not settings.inbound_capture_enabled
    assert not settings.event_export_enabled and not settings.event_spool_enabled
    assert not settings.history_sync_enabled
    assert settings.history_retention_days == 0
    assert settings.influxdb_history_bucket is None
    assert not settings.influxdb_history_shared_bucket
    assert settings.history_ledger_db_path.name == "rct-history.db"


_GATEWAY_ENV = {
    "TRANSPORT_MODE": "inbound",
    "INBOUND_BIND_ADDRESS": "127.0.0.1",
    "INBOUND_PORT": "9900",
    "INBOUND_ALLOWED_PEERS": "10.0.0.0/24",
    "INBOUND_PUSH_MODE": "registered_push",
    "INBOUND_PAS_PERIOD_WRITE": "true",
    "INBOUND_CAPTURE_ENABLED": "true",
}


def test_gateway_settings_are_admin_settings_not_operator_fields() -> None:
    names = {name.lower() for name in _GATEWAY_ENV}
    assert not names & OPERATOR_FIELDS
    assert {
        "event_export_enabled",
        "event_spool_enabled",
        "history_sync_enabled",
        "history_retention_days",
        "influxdb_history_bucket",
        "influxdb_history_shared_bucket",
        "history_ledger_db_path",
    } <= OPERATOR_FIELDS


def test_gateway_environment_is_ignored_with_a_warning(
    monkeypatch, tmp_path, caplog
) -> None:
    monkeypatch.setenv("DEVICES", "wr1=10.0.0.5:8899")
    monkeypatch.setenv("HISTORY_LEDGER_DB_PATH", str(tmp_path / "h.db"))
    for name, value in _GATEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    with caplog.at_level("INFO", logger="app.config"):
        settings = load_settings()
    assert settings.transport_mode is TransportMode.OUTBOUND
    assert settings.inbound_port == 8899
    assert not settings.inbound_allowed_peers
    assert settings.history_ledger_db_path == tmp_path / "h.db"
    messages = _ignored_messages(caplog)
    assert all(name in messages["WARNING"] for name in _GATEWAY_ENV)
    assert "9900" not in messages["WARNING"]


_TSDB = {"db_type": "questdb", "questdb_hostname": "localhost"}
def test_inbound_mode_never_enables_write_support() -> None:
    settings = Settings(
        devices="wr1=10.0.0.5:8899",
        transport_mode="inbound",
        inbound_allowed_peers=["10.0.0.0/8"],
        enable_write_support=True,
        **_TSDB,
    )
    assert settings.enable_write_support is False
    assert Settings(devices="wr1=10.0.0.5:8899", enable_write_support=True).enable_write_support
def test_inbound_requires_a_tsdb_setting() -> None:
    peers = {"inbound_allowed_peers": ["10.0.0.0/24"]}
    detail = _fail_init(transport_mode="inbound", **peers)
    assert "TSDB" in detail
    for tsdb in (
        {"db_type": "questdb", "questdb_hostname": "localhost"},
        {
            "db_type": "influxdb_v2",
            "influxdb_hostname": "localhost",
            "influxdb_organization": "org",
            "influxdb_bucket": "bucket",
            "influxdb_token": "token",
        },
    ):
        settings = Settings(_env_file=None, transport_mode="inbound", **peers, **tsdb)
        assert settings.tsdb_configured
    assert not Settings(_env_file=None).tsdb_configured
def test_inbound_with_incomplete_tsdb_is_still_rejected() -> None:
    detail = _fail_init(
        transport_mode="inbound", inbound_allowed_peers=["10.0.0.0/24"], db_type="influxdb_v2"
    )
    assert "INFLUXDB" in detail.upper()
def test_the_gateway_implies_the_event_pipeline_without_changing_the_stored_flags() -> None:
    inbound = Settings(_env_file=None, transport_mode="inbound", inbound_allowed_peers=["10.0.0.0/24"], **_TSDB)
    assert inbound.event_export_active and inbound.event_spool_active
    assert not inbound.event_export_enabled and not inbound.event_spool_enabled
    outbound = Settings(_env_file=None, **_TSDB)
    assert not outbound.event_export_active and not outbound.event_spool_active
    opted_in = Settings(_env_file=None, event_export_enabled=True, **_TSDB)
    assert opted_in.event_export_active and not opted_in.event_spool_active
def test_inbound_requires_allowed_peers() -> None:
    assert "INBOUND_ALLOWED_PEERS" in _fail_init(transport_mode="inbound", **_TSDB)


def test_inbound_rejects_automatic_dispatch() -> None:
    detail = _fail_init(
        transport_mode="inbound",
        inbound_allowed_peers=["10.0.0.0/24"],
        enable_automatic_dispatch=True,
        **_TSDB,
    )
    assert "ENABLE_AUTOMATIC_DISPATCH" in detail


def test_pas_period_write_needs_registered_push() -> None:
    assert "INBOUND_PAS_PERIOD_WRITE" in _fail_init(inbound_pas_period_write=True)
    Settings(
        _env_file=None,
        inbound_pas_period_write=True,
        inbound_push_mode="registered_push",
    )


@pytest.mark.parametrize("flag", ["event_export_enabled", "history_sync_enabled"])
def test_event_export_and_history_sync_need_a_tsdb_backend(flag) -> None:
    assert "DB_TYPE" in _fail_init(**{flag: True})
    Settings(
        _env_file=None,
        db_type="questdb",
        questdb_hostname="localhost",
        **{flag: True},
    )


def test_influx_history_sync_needs_a_bucket_unless_shared() -> None:
    influx = {
        "db_type": "influxdb_v2",
        "influxdb_hostname": "localhost",
        "influxdb_organization": "o",
        "influxdb_bucket": "live",
        "influxdb_token": "t",
        "history_sync_enabled": True,
    }
    assert "INFLUXDB_HISTORY_BUCKET" in _fail_init(**influx)
    Settings(_env_file=None, influxdb_history_bucket="history", **influx)
    Settings(_env_file=None, influxdb_history_shared_bucket=True, **influx)


def test_shared_influx_bucket_logs_a_warning_once(caplog) -> None:
    config_module._WARNED.clear()
    influx = {
        "db_type": "influxdb_v2",
        "influxdb_hostname": "localhost",
        "influxdb_organization": "o",
        "influxdb_bucket": "live",
        "influxdb_token": "t",
        "influxdb_history_shared_bucket": True,
    }
    with caplog.at_level("WARNING", logger="app.config"):
        Settings(_env_file=None, **influx)
    assert "retention of the InfluxDB bucket also applies" in caplog.text


_HOSTS = st.one_of(
    st.ip_addresses(v=4).map(str),
    st.ip_addresses(v=6).map(str),
    st.sampled_from(["inverter.local", "wr1", "localhost"]),
)
_NETWORKS = st.one_of(
    st.ip_addresses(v=4).flatmap(
        lambda a: st.integers(8, 32).map(lambda p: str(ip_network(f"{a}/{p}", strict=False)))
    ),
    st.ip_addresses(v=6).flatmap(
        lambda a: st.integers(32, 128).map(lambda p: str(ip_network(f"{a}/{p}", strict=False)))
    ),
)


# Feature: inbound-push-gateway, Property 45: host and allowlist validation
@hyp_settings(max_examples=100, deadline=None)
@given(
    hosts=st.lists(_HOSTS, min_size=1, max_size=3, unique=True),
    peers=st.lists(_NETWORKS, max_size=3),
)
def test_inbound_accepts_exactly_ip_hosts_inside_a_non_empty_allowlist(hosts, peers) -> None:
    devices = ",".join(f"d{i}=[{h}]:8899" if ":" in h else f"d{i}={h}:8899" for i, h in enumerate(hosts))
    networks = [ip_network(p) for p in peers]

    def inside(host: str) -> bool:
        try:
            address = ip_address(host)
        except ValueError:
            return False
        return any(address in n for n in networks)

    expected = bool(networks) and all(inside(h) for h in hosts)
    try:
        Settings(
            _env_file=None,
            devices=devices,
            transport_mode="inbound",
            inbound_allowed_peers=peers,
            **_TSDB,
        )
        accepted = True
    except ValidationError:
        accepted = False
    assert accepted is expected


# --- Hardware gates (Requirement 9) and gate-dependent rejection (8.9, 21.5) ---


@pytest.fixture
def gates(tmp_path) -> GateStore:
    ledger = LedgerDb(tmp_path / "ledger" / "rct-history.db")
    ledger.migrate()
    return GateStore(ledger)


def test_every_gate_starts_open(gates) -> None:
    report = gates.report()
    assert set(report) == set(GateId)
    assert all(r.state is GateState.OPEN and r.found_at is None for r in report.values())


def test_ledger_migration_is_idempotent_and_refuses_a_newer_file(tmp_path) -> None:
    ledger = LedgerDb(tmp_path / "ledger.db")
    ledger.migrate()
    ledger.migrate()
    with ledger.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(ValueError, match="newer than this build"):
        ledger.migrate()


def test_gate_go_requires_a_capture_reference(gates) -> None:
    with pytest.raises(ValueError, match="capture reference"):
        gates.set(GateId.G2, GateState.GO, "alice")
    with pytest.raises(ValueError, match="capture reference"):
        gates.set(GateId.G2, GateState.GO, "alice", capture_ref="  ")
    assert gates.get(GateId.G2).state is GateState.OPEN


def test_gate_finding_round_trip_survives_a_reopen(gates, tmp_path) -> None:
    gates.set(GateId.G3, GateState.GO, "alice", capture_ref="cap-1", firmware="2.6.1")
    reopened = open_gate_store(
        Settings(_env_file=None, history_ledger_db_path=tmp_path / "ledger" / "rct-history.db")
    )
    report = reopened.get(GateId.G3)
    assert (report.state, report.operator, report.capture_ref, report.firmware) == (
        GateState.GO,
        "alice",
        "cap-1",
        "2.6.1",
    )
    assert report.found_at is not None and report.found_at.tzinfo is not None


# Feature: inbound-push-gateway, Property 14: gates never become go on their own
@hyp_settings(max_examples=100, deadline=None)
@given(
    events=st.lists(
        st.tuples(
            st.sampled_from(list(GateId)),
            st.sampled_from([GateState.OPEN, GateState.NO_GO]),
            st.booleans(),
        ),
        max_size=12,
    )
)
def test_no_event_sequence_without_an_operator_go_sets_a_gate_to_go(tmp_path_factory, events) -> None:
    store = open_gate_store(
        Settings(_env_file=None, history_ledger_db_path=tmp_path_factory.mktemp("g") / "l.db")
    )
    for gate, state, with_evidence in events:
        store.set(gate, state, "system-test", capture_ref="c" if with_evidence else None)
        # an evidence-less go attempt is refused and changes nothing
        with pytest.raises(ValueError, match="capture reference"):
            store.set(gate, GateState.GO, "system-test")
    assert all(r.state is not GateState.GO for r in store.report().values())


_INBOUND = {
    "devices": "wr1=10.0.0.5:8899",
    "transport_mode": "inbound",
    "inbound_allowed_peers": ["10.0.0.0/24"],
    **_TSDB,
    "db_type": "questdb",
    "questdb_hostname": "localhost",
}


def test_no_go_gates_reject_dependent_settings_in_inbound_mode(gates) -> None:
    history = Settings(_env_file=None, history_sync_enabled=True, **_INBOUND)
    push = Settings(_env_file=None, inbound_push_mode="registered_push", **_INBOUND)
    check_gate_dependencies(history, gates)
    check_gate_dependencies(push, gates)  # open gates do not reject
    gates.set(GateId.G3, GateState.NO_GO, "alice")
    with pytest.raises(ConfigError, match="gate_no_go"):
        check_gate_dependencies(history, gates)
    check_gate_dependencies(push, gates)
    gates.set(GateId.G4, GateState.NO_GO, "alice")
    with pytest.raises(ConfigError, match="gate_no_go"):
        check_gate_dependencies(push, gates)


def test_no_go_gates_do_not_affect_outbound_mode(gates) -> None:
    gates.set(GateId.G3, GateState.NO_GO, "alice")
    outbound = Settings(
        _env_file=None,
        db_type="questdb",
        questdb_hostname="localhost",
        history_sync_enabled=True,
    )
    check_gate_dependencies(outbound, gates)


def test_inbound_rejects_two_endpoints_on_one_host() -> None:
    with pytest.raises(ValidationError) as info:
        Settings(
            _env_file=None,
            transport_mode="inbound",
            inbound_allowed_peers=["10.0.0.0/24"],
            devices="a=10.0.0.5:8899,b=10.0.0.5:9000",
            **_TSDB,
        )
    assert "share a host" in str(info.value)
