"""Poll once a day and retain historical readings across restarts."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from time import monotonic

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CodeRejected,
    InvalidAuth,
    MFARequired,
    MontpellierClient,
    PortalError,
    PortalSession,
    TemporaryError,
)
from .const import (
    CONF_CONTRACT,
    CONF_COST_ENABLED,
    CONF_SPREAD_MISSING_DAYS,
    CONF_TARIFFS,
    DOMAIN,
    NAME,
)
from .contract import ContractSummary
from .history import (
    PARIS,
    Reading,
    decode_history,
    encode_history,
    hourly_totals,
    merge_readings,
    spread_missing_days,
)
from .http import PortalTransport
from .intervals import suspected_duplicate
from .mailbox import Mailbox, MailboxAuthError, MailboxError
from .periods import Periods, periods
from .schedule import next_catch_up, reading_overdue
from .session import SessionCache
from .statistics import WaterCostStatistics, WaterStatistics
from .tariffs import decode_tariffs, estimate_costs

_LOGGER = logging.getLogger(__name__)
MIN_REFRESH_INTERVAL = 60
DAILY_REFRESH_TIME = time(5, 15)
# Each automatic sign-in sends one email. Never request them in a loop.
CODE_REQUEST_INTERVAL = 3600
CODE_POLL_INTERVAL = 15
MAX_CODE_ATTEMPTS = 3


class WaterCoordinator(DataUpdateCoordinator[tuple[Reading, ...]]):
    """Fetch, persist and publish a contract's meter history."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, transport: PortalTransport,
        cache: SessionCache, session: PortalSession,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=NAME,
            config_entry=entry,
        )
        contract_key = entry.unique_id
        assert contract_key is not None
        self.contract_key = contract_key
        self._contract = entry.data[CONF_CONTRACT]
        self._session_cache = cache
        self._client = MontpellierClient(
            transport, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], session
        )
        self.summary = ContractSummary(self, self._client, self._contract)
        self._store: Store[dict] = Store(
            hass, 1, f"{DOMAIN}.{contract_key}", private=True, atomic_writes=True
        )
        self._statistics = WaterStatistics(hass, contract_key)
        self._cost_statistics = WaterCostStatistics(hass, contract_key)
        self._readings: tuple[Reading, ...] = ()
        self._period_cache: tuple[date, Periods] | None = None
        self.last_sync: datetime | None = None
        self._failures = 0
        self._next_attempt = 0.0
        self._needs_publish = True
        # Shared across reloads of this entry, reset when Home Assistant restarts.
        self._code_requests: dict[str, float] = hass.data.setdefault(f"{DOMAIN}.code_requests", {})
        self._sign_in: asyncio.Task[None] | None = None
        self._needs_code = False
        self._cancel_daily_refresh: Callable[[], None] | None = None
        self._cancel_retry: Callable[[], None] | None = None
        self._cancel_catch_up: Callable[[], None] | None = None

    @callback
    def async_schedule_daily_refresh(self) -> None:
        """Schedule the next 05:15 in Paris independently of other refreshes."""
        now = dt_util.utcnow().astimezone(PARIS)
        next_refresh = datetime.combine(now.date(), DAILY_REFRESH_TIME, PARIS)
        if next_refresh <= now:
            next_refresh += timedelta(days=1)
        self._cancel_daily_refresh = async_track_point_in_utc_time(
            self.hass, self._async_daily_refresh, dt_util.as_utc(next_refresh)
        )

    async def _async_daily_refresh(self, _scheduled_time: datetime) -> None:
        if self._cancel_daily_refresh is None or self.hass.is_stopping:
            return
        self.async_schedule_daily_refresh()
        if self.config_entry.pref_disable_polling:
            return
        if self._signed_out:
            return
        await self.async_manual_refresh()
        self.async_schedule_catch_up()

    @callback
    def async_schedule_catch_up(self) -> None:
        """Look again later today when the previous day's reading is still missing."""
        if self._cancel_catch_up:
            self._cancel_catch_up()
            self._cancel_catch_up = None
        now = dt_util.utcnow()
        if not reading_overdue(self.latest, now.astimezone(PARIS).date()):
            return
        if (slot := next_catch_up(now)) is None:
            return
        self._cancel_catch_up = async_call_later(
            self.hass, (slot - now).total_seconds(), self._async_catch_up_refresh
        )

    async def _async_catch_up_refresh(self, _now: datetime) -> None:
        self._cancel_catch_up = None
        if self._cancel_daily_refresh is None or self.hass.is_stopping:
            return
        if self.config_entry.pref_disable_polling:
            return
        if self._signed_out:
            return
        if not reading_overdue(self.latest, dt_util.now(PARIS).date()):
            return
        await self.async_manual_refresh()
        self.async_schedule_catch_up()

    async def _async_retry_refresh(self, _now: datetime) -> None:
        self._cancel_retry = None
        if (
            self._cancel_daily_refresh
            and not self.hass.is_stopping
            and not self.config_entry.pref_disable_polling
        ):
            await self.async_request_refresh()

    async def async_shutdown(self) -> None:
        """Stop the daily and retry timers when the entry unloads."""
        if self._cancel_daily_refresh:
            self._cancel_daily_refresh()
            self._cancel_daily_refresh = None
        if self._cancel_retry:
            self._cancel_retry()
            self._cancel_retry = None
        if self._cancel_catch_up:
            self._cancel_catch_up()
            self._cancel_catch_up = None
        await super().async_shutdown()

    @property
    def readings(self) -> tuple[Reading, ...]:
        """Return the cached history, kept across outages and restarts."""
        return self._readings

    @property
    def latest(self) -> Reading | None:
        """Return the latest cached reading even during an outage."""
        return self._readings[-1] if self._readings else None

    @property
    def statistic_id(self) -> str:
        """Return the identifier displayed in the Energy setup."""
        return self._statistics.statistic_id

    @property
    def first_volume_day(self) -> date | None:
        """Return the first cached measurement that can be priced."""
        return next(
            (reading.day for reading in self._readings if reading.volume_litres is not None),
            None,
        )

    @property
    def totals_readings(self) -> tuple[Reading, ...]:
        """Return the readings used for totals, with skipped days estimated if enabled."""
        if self.config_entry.options.get(CONF_SPREAD_MISSING_DAYS, False):
            return spread_missing_days(self._readings)
        return self._readings

    @callback
    def async_publish_statistics(self) -> None:
        """Republish the water series, e.g. after the skipped-day option changes."""
        self._statistics.publish(hourly_totals(self.totals_readings))
        self.async_publish_costs()

    @property
    def calendar_totals(self) -> Periods:
        """Share a single calculation across sensors until local midnight or an update."""
        today = dt_util.utcnow().astimezone(PARIS).date()
        if self._period_cache is None or self._period_cache[0] != today:
            options = self.config_entry.options
            prices = (
                decode_tariffs(options.get(CONF_TARIFFS, []))
                if options.get(CONF_COST_ENABLED) else ()
            )
            self._period_cache = (today, periods(self.totals_readings, today, prices))
        return self._period_cache[1]

    @callback
    def async_publish_costs(self) -> None:
        """Update estimated costs using cached readings and the stored tariff history."""
        self._period_cache = None
        options = self.config_entry.options
        if options.get(CONF_COST_ENABLED):
            tariffs = decode_tariffs(options.get(CONF_TARIFFS, []))
            self._cost_statistics.publish(estimate_costs(self.totals_readings, tariffs))

    async def async_manual_refresh(self) -> None:
        """Respect the refresh cooldown and any server rate limit."""
        if self._signed_out:
            return
        if monotonic() >= self._next_attempt:
            await self.async_request_refresh()

    @property
    def _can_request_code(self) -> bool:
        """Return whether a code may be requested and read without the subscriber."""
        last = self._code_requests.get(self.contract_key)
        return Mailbox.from_options(self.config_entry.options) is not None and (
            last is None or monotonic() - last >= CODE_REQUEST_INTERVAL
        )

    @property
    def _signed_out(self) -> bool:
        """Return whether only the subscriber can restore the connection."""
        return (
            not self.last_update_success
            and isinstance(self.last_exception, ConfigEntryAuthFailed)
            and not (self._needs_code and self._can_request_code)
        )

    @callback
    def _async_start_sign_in(self) -> bool:
        """Sign in with the code read from the mailbox, without delaying Home Assistant."""
        if self._sign_in is not None:
            return True
        if not self._can_request_code:
            return False
        self._sign_in = self.config_entry.async_create_background_task(
            self.hass, self._async_sign_in(), f"{DOMAIN} sign-in",
            # The refresh in progress must finish before the result is reported.
            eager_start=False,
        )
        return True

    @property
    def waiting_for_code(self) -> bool:
        """Return whether an automatic sign-in is in progress."""
        return self._sign_in is not None

    async def _async_sign_in(self) -> None:
        """Request one code, read it from the mailbox, then resume the readings."""
        try:
            await self._async_sign_in_with_mailbox()
        except (TemporaryError, MailboxError) as err:
            if not isinstance(err, MailboxAuthError) and self._can_request_code:
                # No code was sent: try again later, as for any outage.
                error = UpdateFailed(str(err))
                self._async_delay_retry(getattr(err, "retry_after", None), started=True)
            else:
                error = ConfigEntryAuthFailed(str(err))
        except InvalidAuth as err:
            self._needs_code = False
            error = ConfigEntryAuthFailed(str(err))
        except PortalError as err:
            error = ConfigEntryAuthFailed(str(err))
        else:
            error = None
        finally:
            self._sign_in = None

        await self._session_cache.save(self._client.session)
        if error is None:
            for flow in list(self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
            self._next_attempt = 0.0
            await self.async_refresh()
            return
        _LOGGER.warning("Automatic sign-in failed: %s", error)
        self.async_set_update_error(error)
        if isinstance(error, ConfigEntryAuthFailed):
            self.config_entry.async_start_reauth(self.hass)

    async def _async_sign_in_with_mailbox(self) -> None:
        mailbox = Mailbox.from_options(self.config_entry.options)
        if mailbox is None:
            raise MFARequired("Mailbox is no longer configured")
        # Checked first, so that no code is sent to an unreadable mailbox.
        marks = await self.hass.async_add_executor_job(mailbox.mark)
        session = self._client.session
        try:
            await self._client.start_login()
        except MFARequired:
            self._code_requests[self.contract_key] = monotonic()
            if not session.waiting:
                raise
        else:
            return

        tried: set[str] = set()
        while session.waiting:
            await asyncio.sleep(CODE_POLL_INTERVAL)
            try:
                codes = await self.hass.async_add_executor_job(mailbox.codes_since, marks)
            except MailboxAuthError:
                raise
            except MailboxError:
                continue
            for found in codes:
                code = found.code
                if code in tried:
                    continue
                if len(tried) >= MAX_CODE_ATTEMPTS:
                    raise CodeRejected("Portal rejected the codes found in the mailbox")
                tried.add(code)
                try:
                    await self._client.submit_code(code)
                except CodeRejected:
                    continue
                if mailbox.delete_used:
                    try:
                        await self.hass.async_add_executor_job(mailbox.delete, found)
                    except MailboxError as err:
                        _LOGGER.warning("Used code message was not deleted: %s", err)
                return
        raise MFARequired(
            "Portal rejected the code found in the mailbox" if tried
            else "No code found in the mailbox"
        )

    @callback
    def _async_delay_retry(self, retry_after: float | None, *, started: bool = False) -> float:
        """Wait 15, 30, 60, then 120 minutes unless the server asks for longer."""
        self._failures = min(self._failures + 1, 4)
        delay = max(900 * 2 ** (self._failures - 1), retry_after or 0)
        self._next_attempt = monotonic() + delay
        if (started or self._cancel_daily_refresh) and not self.config_entry.pref_disable_polling:
            if self._cancel_retry:
                self._cancel_retry()
            self._cancel_retry = async_call_later(self.hass, delay, self._async_retry_refresh)
        return delay

    async def _async_setup(self) -> None:
        if (stored := await self._store.async_load()) is not None:
            self._readings = decode_history(stored)

    async def _async_update_data(self) -> tuple[Reading, ...]:
        if monotonic() < self._next_attempt:
            if self.last_update_success:
                return self._readings
            raise UpdateFailed(
                "Portal retry is delayed", retry_after=max(1, self._next_attempt - monotonic())
            )

        self._next_attempt = monotonic() + MIN_REFRESH_INTERVAL
        if self._cancel_retry:
            self._cancel_retry()
            self._cancel_retry = None
        try:
            returned = await self._client.fetch_readings(self._contract)
        except MFARequired as err:
            await self._session_cache.save(self._client.session)
            self._needs_code = True
            if self._async_start_sign_in():
                return self._readings
            raise ConfigEntryAuthFailed(str(err)) from None
        except InvalidAuth as err:
            self._needs_code = False
            raise ConfigEntryAuthFailed(str(err)) from None
        except TemporaryError as err:
            delay = self._async_delay_retry(err.retry_after)
            raise UpdateFailed(str(err), retry_after=delay) from None
        except PortalError as err:
            self._failures = 0
            raise UpdateFailed(str(err)) from None

        self._failures = 0
        merged = merge_readings(self._readings, returned)
        if merged != self._readings:
            if suspected_duplicate(merged, self._readings):
                raise UpdateFailed(
                    "Repeated positive volume at an unchanged meter index. "
                    "Previous history retained pending verification."
                )
            await self._store.async_save(encode_history(merged))
            self._readings = merged
            self._needs_publish = True

        if self._needs_publish:
            self._statistics.publish(hourly_totals(self.totals_readings))
            self._needs_publish = False

        self.async_publish_costs()
        self.last_sync = dt_util.utcnow()
        self.summary.schedule()
        return self._readings


WaterConfigEntry = ConfigEntry[WaterCoordinator]
