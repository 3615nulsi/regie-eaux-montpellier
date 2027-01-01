"""Run the config flow, entities and statistics against Home Assistant Core."""

from datetime import date, datetime, timedelta, timezone
from functools import partial
from json import loads
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.components.recorder.common import async_recorder_block_till_done

from homeassistant.components.energy import validate as energy_validation
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry
from homeassistant.util import dt as dt_util

from custom_components.regie_eaux_montpellier.api import (
    DEFAULT_CONTRACT,
    GENERATE_TOKEN,
    LOGIN,
    PORTAL_APP,
    Response,
    VALIDATE_MFA,
)
from custom_components.regie_eaux_montpellier.const import (
    CONF_ALERT_THRESHOLD,
    CONF_CONTRACT,
    CONF_COST_ENABLED,
    CONF_TARIFFS,
    DOMAIN,
)
from custom_components.regie_eaux_montpellier.history import PARIS
from custom_components.regie_eaux_montpellier.http import PortalTransport

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
INPUT = {"username": "test-login", "password": "test-password", CONF_CONTRACT: "TEST"}
COORDINATOR = "custom_components.regie_eaux_montpellier.coordinator"


@pytest.fixture
def portal():
    """Control the portal transport without contacting a network."""
    state = {
        "status": 200,
        "request_count": 0,
        "emails": 0,
        "payload": loads((FIXTURES / "readings.json").read_text(encoding="utf-8")),
        "default_contract": {"numeroContrat": "TEST", "isDefautContrat": True},
    }
    script = (FIXTURES / "portal_app.js").read_text(encoding="utf-8")

    async def request(self, method, path, *, headers=None, json=None, read_text=False):
        state["request_count"] += 1
        if (method, path) == ("GET", "/"):
            assert headers["Accept"].startswith("text/html")
            return Response(200, {}, None)
        if (method, path) == ("GET", PORTAL_APP):
            assert headers["Accept"] == "*/*"
            assert read_text
            return Response(200, {}, script)
        if (method, path) == ("POST", GENERATE_TOKEN):
            assert headers["Token"] == json["AccessKey"] == "test-app-key"
            assert json["ClientId"] == "test-client"
            return Response(200, {}, {"token": "openToken-fixture"})
        if (method, path) == ("POST", LOGIN):
            assert headers["Token"] == "openToken-fixture"
            if state.get("mfa"):
                state["emails"] = state["emails"] + 1
                state["jar"] = self._session.cookie_jar
                return Response(200, {}, {"isMFA": True, "tokenAuthentique": "pending"})
            if state["status"] == 401:
                return Response(401, {}, None)
            return Response(200, {}, {"tokenAuthentique": "fixture"})
        if (method, path) == ("GET", DEFAULT_CONTRACT):
            assert headers["Token"] == "fixture"
            return Response(200, {}, state["default_contract"])
        if (method, path) == ("POST", VALIDATE_MFA):
            assert headers["Token"] == "pending"
            assert state["jar"] is self._session.cookie_jar
            if json["ActivationCode"] != "SAMPLE":
                return Response(400, {}, None)
            state["status"] = 200
            return Response(200, {}, {
                "tokenAuthentique": "fixture",
                "expirationDate": "2099-01-01T10:00:00+01:00",
            })
        assert method == "GET" and path.endswith("/TEST")
        assert headers["Token"] == "fixture"
        if "jar" in state:
            assert state["jar"] is self._session.cookie_jar
        if state["status"] != 200:
            return Response(state["status"], {"Retry-After": "1800"}, None)
        return Response(200, {}, state["payload"])

    with patch.object(PortalTransport, "request", request):
        yield state


async def add_contract(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert flow["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    return result["result"]


def entity_state(hass, entry, platform, key):
    registry = entity_registry.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")
    return hass.states.get(entity_id)


async def recorded_hours(hass, statistic_id):
    await async_recorder_block_till_done(hass)
    series = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 11, 16, tzinfo=timezone.utc),
        datetime(2026, 11, 20, tzinfo=timezone.utc),
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return series[statistic_id]


async def test_config_flow_entities_and_external_statistics(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    index = entity_state(hass, entry, "sensor", "meter_index")
    assert float(index.state) == 484.838
    assert "state_class" not in index.attributes
    assert float(entity_state(hass, entry, "sensor", "last_volume").state) == 533
    status = entity_state(hass, entry, "binary_sensor", "portal_status")
    assert status.state == "on"
    statistic_id = status.attributes["energy_statistic_id"]
    rows = await recorded_hours(hass, statistic_id)
    assert [row["sum"] for row in rows] == pytest.approx([0, 0.429, 0.429, 0.839, 0.839, 1.372])
    assert [datetime.fromtimestamp(row["start"], PARIS).day for row in rows] == [17, 17, 18, 18, 19, 19]

    # Restart the integration with a rolling response and a correction. Its
    # cached history must remain usable and all existing hours must be upserted.
    first, second, *_ = portal["payload"]["resultats"]
    first["volumeConsoEnLitres"] = 500
    first["volumeConsoEnM3"] = 0.500
    portal["payload"] = {"nbTotalResultats": 2, "resultats": [first, second]}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    corrected = await recorded_hours(hass, statistic_id)
    assert [row["start"] for row in corrected] == [row["start"] for row in rows]
    assert [row["sum"] for row in corrected] == pytest.approx([0, 0.429, 0.429, 0.839, 0.839, 1.339])

    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await recorded_hours(hass, statistic_id) == corrected


@pytest.mark.parametrize(
    ("first_refresh", "next_refresh"),
    [
        (
            datetime(2026, 3, 28, 4, 15, tzinfo=timezone.utc),
            datetime(2026, 3, 29, 3, 15, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 10, 24, 3, 15, tzinfo=timezone.utc),
            datetime(2026, 10, 25, 4, 15, tzinfo=timezone.utc),
        ),
    ],
)
async def test_daily_refresh_keeps_paris_time_on_dst_changes(
    hass, recorder_mock, portal, freezer, first_refresh, next_refresh
):
    freezer.move_to(first_refresh - timedelta(hours=2))
    with (
        patch(f"{COORDINATOR}.async_track_point_in_utc_time") as schedule,
        patch(f"{COORDINATOR}.monotonic", return_value=0) as clock,
    ):
        entry = await add_contract(hass)
        assert schedule.call_args.args[2] == first_refresh
        refresh = schedule.call_args.args[1]
        before = portal["request_count"]

        clock.return_value = 3600
        await entry.runtime_data.async_manual_refresh()
        assert portal["request_count"] > before
        assert schedule.call_count == 1

        freezer.move_to(first_refresh)
        clock.return_value = 7200
        with patch.object(entry.runtime_data, "async_manual_refresh", new_callable=AsyncMock) as refresh_now:
            await refresh(first_refresh)
            refresh_now.assert_awaited_once()
        assert schedule.call_args.args[2] == next_refresh

        assert await hass.config_entries.async_unload(entry.entry_id)
        schedule.return_value.assert_called_once()


async def test_rate_limit_retry_preserves_the_daily_schedule(hass, recorder_mock, portal):
    with (
        patch(f"{COORDINATOR}.async_track_point_in_utc_time") as schedule,
        patch(f"{COORDINATOR}.async_call_later") as schedule_retry,
        patch(f"{COORDINATOR}.monotonic", return_value=0) as clock,
    ):
        entry = await add_contract(hass)
        daily_refresh = schedule.call_args.args[2]
        portal["status"] = 429
        clock.return_value = 3600
        await entry.runtime_data.async_refresh()
        assert not entry.runtime_data.last_update_success
        assert schedule_retry.call_args.args[1] == 1800

        clock.return_value = 5400
        portal["status"] = 200
        await schedule_retry.call_args.args[2](dt_util.utcnow())
        assert entry.runtime_data.last_update_success
        schedule.assert_called_once()
        assert schedule.call_args.args[2] == daily_refresh


async def test_config_flow_uses_the_default_contract(hass, recorder_mock, portal):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    without_contract = {key: value for key, value in INPUT.items() if key != CONF_CONTRACT}
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], without_contract)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONTRACT] == "TEST"
    await hass.async_block_till_done()


async def test_config_flow_reports_a_missing_default_contract(hass, recorder_mock, portal):
    portal["default_contract"] = {}
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {**INPUT, CONF_CONTRACT: "  "}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "no_default_contract"}


async def test_reauth_preserves_contract_and_entry(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    portal["status"] = 401
    with patch("custom_components.regie_eaux_montpellier.coordinator.monotonic", return_value=10**12):
        await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    flow = next(
        result for result in hass.config_entries.flow.async_progress()
        if result["handler"] == DOMAIN and result["context"]["source"] == SOURCE_REAUTH
    )
    response = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "test-login", "password": "bad"}
    )
    assert response["errors"] == {"base": "invalid_auth"}
    portal["status"] = 200
    response = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "test-login", "password": "new-test-password"}
    )
    assert response["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_CONTRACT] == "TEST"
    assert entry.data["password"] == "new-test-password"
    assert entity_state(hass, entry, "sensor", "meter_index") is not None


async def test_estimated_cost_options_publish_energy_statistics(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    status = entity_state(hass, entry, "binary_sensor", "portal_status")
    water_id = status.attributes["energy_statistic_id"]
    cost_id = f"{DOMAIN}:cout_{entry.unique_id}"
    water_rows = await recorded_hours(hass, water_id)
    get_cost_metadata = partial(get_metadata, hass, statistic_ids={cost_id})
    assert not await get_instance(hass).async_add_executor_job(get_cost_metadata)

    options = {
        CONF_ALERT_THRESHOLD: 600,
        CONF_COST_ENABLED: True,
        "price_per_m3": 3.6078,
        "tariff_effective_from": "2026-11-17",
    }
    request_count = portal["request_count"]
    coordinator = entry.runtime_data
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] is FlowResultType.FORM
    defaults = {str(key.schema): key.default() for key in flow["data_schema"].schema}
    assert defaults[CONF_COST_ENABLED] is False
    assert defaults["price_per_m3"] == 3.6078
    assert defaults["tariff_effective_from"] == "2026-11-17"
    result = await hass.config_entries.options.async_configure(flow["flow_id"], options)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is coordinator
    assert entry.options[CONF_ALERT_THRESHOLD] == 600
    assert portal["request_count"] == request_count

    cost_rows = await recorded_hours(hass, cost_id)
    assert [row["start"] for row in cost_rows] == [row["start"] for row in water_rows]
    assert [row["sum"] for row in cost_rows] == pytest.approx(
        [0, 1.5477462, 1.5477462, 3.0269442, 3.0269442, 4.9499016]
    )
    assert await recorded_hours(hass, water_id) == water_rows

    metadata = await get_instance(hass).async_add_executor_job(get_cost_metadata)
    assert metadata[cost_id][1]["unit_of_measurement"] == "EUR"
    assert metadata[cost_id][1]["source"] == DOMAIN
    assert metadata[cost_id][1]["has_sum"] is True

    manager = SimpleNamespace(
        data={
            "energy_sources": [
                {"type": "water", "stat_energy_from": water_id, "stat_cost": cost_id}
            ],
            "device_consumption": [],
        }
    )
    with patch.object(energy_validation.data, "async_get_manager", AsyncMock(return_value=manager)):
        validation = await energy_validation.async_validate(hass)
    assert validation.as_dict()["energy_sources"] == [[]]

    today = dt_util.utcnow().astimezone(PARIS).date()
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    rejected = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {**options, "price_per_m3": 4.1234, "tariff_effective_from": today.isoformat()},
    )
    assert rejected["errors"] == {"tariff_effective_from": "retroactive_tariff"}
    next_rate_day = max(today + timedelta(days=1), date(2026, 11, 20))
    options.update(price_per_m3=4.1234, tariff_effective_from=next_rate_day.isoformat())
    result = await hass.config_entries.options.async_configure(flow["flow_id"], options)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert await recorded_hours(hass, cost_id) == cost_rows

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**options, CONF_COST_ENABLED: False}
    )
    await hass.async_block_till_done()
    first = portal["payload"]["resultats"][0]
    first["volumeConsoEnLitres"] = 500
    first["volumeConsoEnM3"] = 0.500
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await recorded_hours(hass, cost_id) == cost_rows
    assert (await recorded_hours(hass, water_id))[-1]["sum"] == pytest.approx(1.339)

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], options)
    await hass.async_block_till_done()
    assert [row["price_per_m3"] for row in entry.options[CONF_TARIFFS]] == ["3.6078", "4.1234"]
    corrected = await recorded_hours(hass, cost_id)
    assert [row["start"] for row in corrected] == [row["start"] for row in cost_rows]
    assert [row["sum"] for row in corrected] == pytest.approx(
        [0, 1.5477462, 1.5477462, 3.0269442, 3.0269442, 4.8308442]
    )

    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await recorded_hours(hass, cost_id) == corrected


async def test_interval_entities_and_local_alert_mode(hass, recorder_mock, portal, freezer):
    freezer.move_to(datetime(2026, 11, 19, 13, tzinfo=timezone.utc))
    portal["payload"]["resultats"][0]["dateReleve"] = "2026-11-19T00:00:00+01:00"
    entry = await add_contract(hass)
    before = portal["request_count"]
    assert float(entity_state(hass, entry, "sensor", "interval_hours").state) == 12
    assert float(entity_state(hass, entry, "sensor", "last_normalized").state) == 1066
    assert entity_state(hass, entry, "sensor", "last_sync").state not in ("unknown", "unavailable")
    assert entity_state(hass, entry, "sensor", "average_7d").state == "unknown"
    assert entity_state(hass, entry, "sensor", "month_change").state == "unknown"
    assert entity_state(hass, entry, "binary_sensor", "stale_reading").state == "off"
    for enabled in (False, True, False):
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"],
            {
                CONF_ALERT_THRESHOLD: 800, "alert_per_day": enabled,
                CONF_COST_ENABLED: True, "price_per_m3": 3.0,
                "tariff_effective_from": "2026-11-17",
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        alert = entity_state(hass, entry, "binary_sensor", "consumption_alert")
        assert alert.state == ("on" if enabled else "off")
        assert alert.attributes["per_day"] == enabled
        for key in ("month_cost", "year_cost"):
            assert float(entity_state(hass, entry, "sensor", key).state) == pytest.approx(
                4.116, abs=0.005
            )
    assert portal["request_count"] == before


async def test_old_readings_and_preserved_ids(hass, recorder_mock, portal, freezer):
    freezer.move_to(datetime(2026, 12, 4, 12, tzinfo=timezone.utc))
    entry = await add_contract(hass)
    status = entity_state(hass, entry, "binary_sensor", "stale_reading")
    assert status.state == "on"
    previous = entity_state(hass, entry, "sensor", "previous_month_volume")
    assert float(previous.state) == pytest.approx(1.372)
    assert previous.attributes["partial"] is True
    assert entity_state(hass, entry, "sensor", "month_cost").state == "unknown"
    before = entity_state(hass, entry, "sensor", "daily_average")
    assert float(before.state) == pytest.approx(1372 * 24 / 66, abs=0.06)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    after = entity_state(hass, entry, "sensor", "daily_average")
    assert after.entity_id == before.entity_id
    assert after.state == before.state


async def test_duplicate_rejection_preserves_cache_and_statistics(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    coordinator = entry.runtime_data
    before = coordinator.data
    original = await recorded_hours(hass, coordinator.statistic_id)
    latest = portal["payload"]["resultats"][0]
    shifted = {**latest, "dateReleve": "2026-11-19T13:00:00+01:00"}
    portal["payload"] = {"nbTotalResultats": 1, "resultats": [shifted]}
    with patch(f"{COORDINATOR}.monotonic", return_value=10**12) as clock:
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert coordinator.latest == before[-1]
        assert await recorded_hours(hass, coordinator.statistic_id) == original
        shifted.update(volumeConsoEnLitres=0, volumeConsoEnM3=0)
        clock.return_value += 120
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.latest.volume_litres == 0
        result = await recorded_hours(hass, coordinator.statistic_id)
        assert result[-1]["sum"] == original[-1]["sum"]


async def test_contract_summary_opt_in(hass, recorder_mock, portal):
    """No traffic by default, independent failures, persistence and removal."""
    entry = await add_contract(hass)
    coord = entry.runtime_data
    before = portal["request_count"]
    assert coord.summary.cache == {}
    data = {
        "balance": "-8,23",
        "invoice": {"dateFacture": "2025-03-02", "montantTTCFacture": 6, "soldeFactureClient": 0},
        "payment": {"numeroContrat": "OTHER"},
        "forecast": "Mai 2028",
        "schedule": [{"dateEcheance": "2099-12-30", "montantTtcEcheance": 15}],
    }
    with patch.object(coord._client, "fetch_summary", new=AsyncMock(
        side_effect=lambda contract, source: data[source]
    )) as fetch:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(flow["flow_id"], {
            CONF_ALERT_THRESHOLD: 0, CONF_COST_ENABLED: False, "price_per_m3": 3.0,
            "tariff_effective_from": "2025-01-01", "billing_enabled": True, "debits_enabled": True,
        })
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert fetch.await_count == 5
        assert portal["request_count"] == before
        assert entity_state(hass, entry, "sensor", "invoice_date").state == "2025-03-02"
        assert float(entity_state(hass, entry, "sensor", "invoice_due").state) == 0
        assert float(entity_state(hass, entry, "sensor", "account_balance").state) == -8.23
        assert entity_state(hass, entry, "sensor", "payment_date").state == "unknown"
        assert entity_state(hass, entry, "sensor", "invoice_month").state == "Mai 2028"
        assert entity_state(hass, entry, "sensor", "debit_date").state == "2099-12-30"
        assert entity_state(hass, entry, "binary_sensor", "portal_status").state == "on"
        await coord.summary.update()
        assert fetch.await_count == 5
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(entity_state(hass, entry, "sensor", "account_balance").state) == -8.23
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done()
    assert entry.runtime_data.summary.cache == {}
    assert entity_state(hass, entry, "sensor", "account_balance").state == "unavailable"


async def test_contract_omits_missing_due_and_respects_backoff(hass, recorder_mock, portal):
    from custom_components.regie_eaux_montpellier.api import TemporaryError

    entry = await add_contract(hass)
    coord = entry.runtime_data
    responses = ["+1,50", {"dateFacture": "2025-03-01", "montantTTCFacture": 10},
                 TemporaryError("busy", retry_after=3600)]
    with patch.object(coord._client, "fetch_summary", new=AsyncMock(side_effect=responses)) as fetch:
        hass.config_entries.async_update_entry(entry, options={"billing_enabled": True})
        await hass.async_block_till_done()
        await coord.summary.update()
        assert fetch.await_count == 3
        assert coord.summary.blocked_until > dt_util.utcnow().timestamp() + 3500
        assert entity_state(hass, entry, "sensor", "invoice_date").state == "2025-03-01"
        registry = entity_registry.async_get(hass)
        for key in ("invoice_due", "debit_date", "debit_total"):
            assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.unique_id}_{key}") is None
        assert entity_state(hass, entry, "binary_sensor", "portal_status").state == "on"


async def test_provider_option_separate_from_billing(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    coord = entry.runtime_data
    responses = {
        "average": {"moyenneJour": 0.245, "du": "2025-03-01", "au": "2025-03-30"},
        "alerts": [{"codeTypeAlarme":"AC","statutAlerte":"ACTIVE","valeurSeuilEnLitre":650,"adresseMail":"ignored"}],
    }
    with patch.object(coord._client, "fetch_summary", new=AsyncMock(
        side_effect=lambda contract, source: responses[source]
    )) as fetch, patch.object(coord._client, "fetch_kind", new=AsyncMock(return_value="actual")) as kind:
        hass.config_entries.async_update_entry(entry, options={"provider_enabled": True, CONF_ALERT_THRESHOLD: 950})
        await hass.async_block_till_done()
        assert fetch.await_count == 2
        average = entity_state(hass, entry, "sensor", "provider_average")
        assert float(average.state) == 245
        assert average.attributes["period_end"] == "2025-03-30"
        assert float(entity_state(hass, entry, "sensor", "provider_threshold").state) == 650
        assert entity_state(hass, entry, "binary_sensor", "provider_alert").state == "on"
        assert entity_state(hass, entry, "binary_sensor", "consumption_alert").attributes["threshold_litres"] == 950
        assert entity_state(hass, entry, "sensor", "reading_kind").state == "actual"
        assert "ignored" not in repr(coord.summary.cache)
        await coord.summary.update()
        assert fetch.await_count == 2
        assert kind.await_count == 1
        hass.config_entries.async_update_entry(entry, options={})
        await hass.async_block_till_done()
        assert not coord.summary.cache
        assert entity_state(hass, entry, "binary_sensor", "provider_alert").state == "unavailable"


async def test_mfa_setup_reload_and_explicit_renewal(hass, recorder_mock, portal):
    portal["mfa"] = True
    flows = hass.config_entries.flow
    flow = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(flow["flow_id"], INPUT)
    assert result["step_id"] == "mfa"
    bad = await flows.async_configure(flow["flow_id"], {"code": "WRONG"})
    assert bad["errors"] == {"base": "invalid_code"}
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done()
    assert dict(entry.data) == INPUT
    assert portal["emails"] == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert portal["emails"] == 1
    assert entry.runtime_data.last_update_success

    portal["status"] = 410
    with patch(COORDINATOR + ".monotonic", return_value=10**12):
        await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    flow = next(f for f in flows.async_progress() if f["handler"] == DOMAIN)
    assert flow["step_id"] == "request_code"
    assert portal["emails"] == 1
    result = await flows.async_configure(flow["flow_id"], {})
    assert result["step_id"] == "mfa"
    assert portal["emails"] == 2
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert portal["emails"] == 2
    assert dict(entry.data) == INPUT


async def test_first_mfa_during_poll_and_expired_code(hass, recorder_mock, portal):
    entry = await add_contract(hass)
    portal.update(mfa=True, status=401)
    coord = entry.runtime_data
    with patch(COORDINATOR + ".monotonic", return_value=10**12):
        await coord.async_refresh()
    await hass.async_block_till_done()
    assert not coord.last_update_success
    flows = hass.config_entries.flow
    flow = next(f for f in flows.async_progress() if f["handler"] == DOMAIN)
    assert flow["step_id"] == "mfa"
    with patch(COORDINATOR + ".monotonic", return_value=10**12 + 120):
        await coord.async_manual_refresh()
    assert portal["emails"] == 1
    with patch("custom_components.regie_eaux_montpellier.api.monotonic", return_value=10**12):
        result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["step_id"] == "request_code"
    assert result["errors"] == {"base": "expired_code"}
    assert portal["emails"] == 1
    await flows.async_configure(flow["flow_id"], {})
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert portal["emails"] == 2


async def test_cold_restart_keeps_mfa_marker_only(hass, recorder_mock, portal):
    """Simulate losing memory after an upgrade and a second cold start."""
    from homeassistant.helpers.storage import Store

    entry = await add_contract(hass)
    portal["mfa"] = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow
    flow = next(f for f in flows.async_progress() if f["handler"] == DOMAIN)
    assert flow["step_id"] == "mfa"
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert portal["emails"] == 1
    store = Store(hass, 1, f"{DOMAIN}.session.{entry.unique_id}", private=True)
    data = await store.async_load()
    assert set(data) == {"account", "requires_mfa"}
    assert data["requires_mfa"] is True
    hass.data[f"{DOMAIN}.sessions"].clear()
    before = portal["request_count"]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert portal["request_count"] == before
    flow = next(f for f in flows.async_progress() if f["handler"] == DOMAIN)
    assert flow["step_id"] == "request_code"
    await flows.async_configure(flow["flow_id"], {})
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.runtime_data.last_update_success
    assert portal["emails"] == 2
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await store.async_load() is None
    assert entry.unique_id not in hass.data[f"{DOMAIN}.sessions"]


SETTINGS = {"host": "imap.example.org", "port": 993, "username": "user", "password": "mail-secret",
            "folder": "INBOX", "sender": "", "delete_used": False}


@pytest.fixture
def mailbox():
    """Replace the mailbox, and only wait for emails in simulated time."""
    from custom_components.regie_eaux_montpellier.mailbox import FoundCode, Mailbox

    state = {"codes": ["SAMPLE"], "error": None, "polls": 0, "deleted": [], "delete_error": None}

    def mark(_self):
        if state["error"]:
            raise state["error"]
        return {"INBOX": 5}

    def delete(_self, found):
        if state["delete_error"]:
            raise state["delete_error"]
        state["deleted"].append(found.code)

    def codes_since(_self, marks):
        assert marks == {"INBOX": 5}
        state["polls"] += 1
        return [FoundCode(code, "INBOX", b"1", 5 + n) for n, code in enumerate(state["codes"])]

    with (
        patch.object(Mailbox, "mark", mark),
        patch.object(Mailbox, "delete", delete),
        patch.object(Mailbox, "codes_since", codes_since),
        patch(COORDINATOR + ".CODE_POLL_INTERVAL", 0),
    ):
        yield state


async def enable_mailbox(hass, entry):
    hass.config_entries.async_update_entry(entry, options={**entry.options, "mailbox": SETTINGS})
    await hass.async_block_till_done()


def reauth_flows(hass):
    return [f for f in hass.config_entries.flow.async_progress() if f["handler"] == DOMAIN]


async def test_mailbox_options(hass, recorder_mock, portal, mailbox):
    from custom_components.regie_eaux_montpellier.mailbox import MailboxAuthError, MailboxError

    entry = await add_contract(hass)
    options = hass.config_entries.options

    async def open_mailbox():
        flow = await options.async_init(entry.entry_id)
        return await options.async_configure(flow["flow_id"], {"mailbox_enabled": True})

    form = await open_mailbox()
    assert form["step_id"] == "mailbox"
    values = {**SETTINGS}
    for error, key in ((MailboxAuthError("x"), "mailbox_auth"), (MailboxError("x"), "mailbox_connect")):
        mailbox["error"] = error
        form = await options.async_configure(form["flow_id"], values)
        assert form["errors"] == {"base": key}
    assert "mail-secret" not in str([(k, k.default) for k in form["data_schema"].schema])
    mailbox["error"] = None
    result = await options.async_configure(form["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["mailbox"] == SETTINGS

    # An empty password keeps the saved one.
    form = await open_mailbox()
    del values["password"]
    await options.async_configure(form["flow_id"], {**values, "sender": "a@example.org"})
    assert entry.options["mailbox"] == {**SETTINGS, "sender": "a@example.org"}

    # Turning the option off forgets the credentials.
    flow = await options.async_init(entry.entry_id)
    await options.async_configure(flow["flow_id"], {"mailbox_enabled": False})
    assert "mailbox" not in entry.options
    assert portal["emails"] == 0


async def test_mailbox_renews_the_session_and_survives_cold_restart(hass, recorder_mock, portal, mailbox):
    entry = await add_contract(hass)
    await enable_mailbox(hass, entry)
    portal.update(mfa=True, status=401)
    coord = entry.runtime_data
    with patch(COORDINATOR + ".monotonic", return_value=10**12):
        await coord.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coord.last_update_success
    assert not reauth_flows(hass)
    requested = portal["emails"]

    # Restart: the session is lost and the sign-in happens after the setup.
    hass.data[f"{DOMAIN}.sessions"].clear()
    hass.data[f"{DOMAIN}.code_requests"].clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.last_update_success
    assert entity_state(hass, entry, "binary_sensor", "portal_status").state == "on"
    assert portal["emails"] == requested + 1
    assert not reauth_flows(hass)


async def test_mailbox_failure_asks_the_user_without_looping(hass, recorder_mock, portal, mailbox):
    entry = await add_contract(hass)
    await enable_mailbox(hass, entry)
    portal.update(mfa=True, status=401)
    mailbox["codes"] = ["WRONG1", "WRONG2", "WRONG3", "WRONG4"]
    coord = entry.runtime_data
    with patch(COORDINATOR + ".monotonic", return_value=10**12):
        await coord.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not coord.last_update_success
    assert len(reauth_flows(hass)) == 1
    requested = portal["emails"]
    with patch(COORDINATOR + ".monotonic", return_value=10**12 + 600):
        await coord.async_manual_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert portal["emails"] == requested

    # The next day, one new attempt succeeds and closes the repair.
    mailbox["codes"] = ["SAMPLE"]
    with patch(COORDINATOR + ".monotonic", return_value=10**12 + 86400):
        await coord.async_manual_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coord.last_update_success
    assert portal["emails"] == requested + 1
    assert not reauth_flows(hass)


async def test_unreachable_mailbox_sends_no_code_and_retries(hass, recorder_mock, portal, mailbox):
    from custom_components.regie_eaux_montpellier.api import PortalSession
    from custom_components.regie_eaux_montpellier.mailbox import MailboxError

    entry = await add_contract(hass)
    await enable_mailbox(hass, entry)
    portal.update(mfa=True, status=401)
    coord = entry.runtime_data
    coord._client.resume(PortalSession(requires_mfa=True))
    mailbox["error"] = MailboxError("offline")
    with patch(COORDINATOR + ".monotonic", return_value=10**12):
        await coord.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert portal["emails"] == 0
    assert not coord.last_update_success
    assert not reauth_flows(hass)
    assert coord._cancel_retry is not None
    mailbox["error"] = None
    with patch(COORDINATOR + ".monotonic", return_value=10**12 + 1000):
        await coord.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coord.last_update_success
    assert portal["emails"] == 1


async def test_default_contract_with_an_emailed_code(hass, recorder_mock, portal):
    portal["mfa"] = True
    flows = hass.config_entries.flow
    flow = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(flow["flow_id"], {**INPUT, CONF_CONTRACT: ""})
    assert result["step_id"] == "mfa"
    result = await flows.async_configure(flow["flow_id"], {"code": "SAMPLE"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONTRACT] == "TEST"
    await hass.async_block_till_done()
    assert result["result"].runtime_data.last_update_success
    assert portal["emails"] == 1


async def test_only_the_accepted_message_is_deleted(hass, recorder_mock, portal, mailbox):
    from custom_components.regie_eaux_montpellier.diagnostics import async_get_config_entry_diagnostics
    from custom_components.regie_eaux_montpellier.mailbox import MailboxError

    entry = await add_contract(hass)
    options = {**entry.options, "mailbox": {**SETTINGS, "delete_used": True}}
    hass.config_entries.async_update_entry(entry, options=options)
    mailbox["codes"] = ["WRONG1", "SAMPLE", "OTHER1"]
    portal["mfa"] = True
    for error in (None, MailboxError("offline")):
        mailbox["delete_error"] = error
        hass.data[f"{DOMAIN}.sessions"].clear()
        hass.data[f"{DOMAIN}.code_requests"].clear()
        await hass.config_entries.async_reload(entry.entry_id)
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["waiting_for_code"] is not diagnostics["last_sync_success"]
        await hass.async_block_till_done(wait_background_tasks=True)
        # A failed deletion does not prevent the readings.
        assert entry.runtime_data.last_update_success
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["last_sync_success"] and not diagnostics["waiting_for_code"]
    assert mailbox["deleted"] == ["SAMPLE"]
