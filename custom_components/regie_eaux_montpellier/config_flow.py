"""User interface configuration and reauthentication."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from hashlib import sha256
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .api import (
    CONTRACT_PATTERN,
    CodeExpired,
    CodeRejected,
    ContractError,
    InvalidAuth,
    LoginProtocolError,
    MFARequired,
    MontpellierClient,
    PortalSession,
    ProtocolError,
    TemporaryError,
)
from .billing import BILLING, DEBITS, PROVIDER
from .const import (
    CONF_ALERT_PER_DAY,
    CONF_ALERT_THRESHOLD,
    CONF_CONTRACT,
    CONF_COST_ENABLED,
    CONF_SPREAD_MISSING_DAYS,
    CONF_TARIFFS,
    DEFAULT_ALERT_THRESHOLD,
    DOMAIN,
    NAME,
)
from .history import PARIS
from .http import PortalTransport
from .mailbox import (
    CONF_MAILBOX,
    CONF_MAILBOX_ENABLED,
    DEFAULT_FOLDER,
    DEFAULT_PORT,
    Mailbox,
    MailboxAuthError,
    MailboxError,
)
from .session import SessionCache
from .tariffs import (
    DEFAULT_PRICE_PER_M3,
    InvalidPrice,
    RetroactiveTariff,
    Tariff,
    decode_tariffs,
    encode_tariffs,
    parse_price,
    set_estimated_tariff,
)

_LOGGER = logging.getLogger(__name__)
_PRICE_FIELD = "price_per_m3"
_EFFECTIVE_DATE_FIELD = "tariff_effective_from"


def _credentials_schema(*, include_contract: bool) -> vol.Schema:
    fields = {
        vol.Required(CONF_USERNAME): TextSelector(),
        vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
    }
    if include_contract:
        # Left empty, the contract the portal opens by default is used.
        fields[vol.Optional(CONF_CONTRACT, default="")] = TextSelector()
    return vol.Schema(fields)


class WaterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Use one config entry per contract."""

    VERSION = 1

    _entry: ConfigEntry | None = None
    _data: dict[str, str]
    _cache: SessionCache
    _session: PortalSession

    def _prepare(self, data: dict[str, str], key: str) -> None:
        self._data = data
        self._cache = SessionCache(self.hass, key, data[CONF_USERNAME])
        self._session = PortalSession()

    def _credentials_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="reauth_confirm" if self._entry else "user",
            data_schema=_credentials_schema(include_contract=self._entry is None),
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the number printed on a water bill."""
        if user_input is None:
            return self._credentials_form({})
        contract = user_input.get(CONF_CONTRACT, "").strip()
        if contract and not CONTRACT_PATTERN.fullmatch(contract):
            return self._credentials_form({CONF_CONTRACT: "invalid_contract"})
        key = await self._claim_contract(contract) if contract else ""
        return await self._credentials(user_input, contract, key)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Do not generate an email merely by opening the repair."""
        self._entry = self._get_reauth_entry()
        assert self._entry.unique_id
        self._prepare(dict(self._entry.data), self._entry.unique_id)
        self._session = await self._cache.load()
        if self._session.requires_mfa:
            if self._session.waiting:
                return self._code_form()
            return self._request_form()
        return self._credentials_form({})

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self._credentials_form({})
        assert self._entry and self._entry.unique_id
        return await self._credentials(
            user_input, self._entry.data[CONF_CONTRACT], self._entry.unique_id
        )

    async def _credentials(self, user_input, contract, key) -> ConfigFlowResult:
        username = user_input[CONF_USERNAME].strip()
        if not username or not user_input[CONF_PASSWORD]:
            return self._credentials_form({"base": "invalid_auth"})
        self._prepare({
            CONF_USERNAME: username,
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            CONF_CONTRACT: contract,
        }, key)
        return await self._validate()

    async def _claim_contract(self, contract: str) -> str:
        """Reserve the contract, so that it cannot be added twice."""
        key = sha256(contract.encode()).hexdigest()[:20]
        await self.async_set_unique_id(key)
        self._abort_if_unique_id_configured()
        return key

    def _code_form(self, error: str | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="mfa",
            data_schema=vol.Schema({
                vol.Optional("code"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional("resend", default=False): BooleanSelector(),
            }),
            errors={"base": error} if error else {},
        )

    def _request_form(self, error: str | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="request_code", data_schema=vol.Schema({}),
            errors={"base": error} if error else {},
        )

    async def async_step_request_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self._request_form()
        return await self._validate()

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self._code_form() if self._session.waiting else self._request_form()
        if user_input.get("resend"):
            return await self._validate()
        if not self._session.waiting:
            return self._request_form("expired_code")
        return await self._validate(user_input.get("code") or "")

    async def _validate(self, code: str | None = None) -> ConfigFlowResult:
        """A successful code must also grant access to this specific contract."""
        transport = PortalTransport(self.hass, self._cache.cookies)
        try:
            client = MontpellierClient(
                transport, self._data[CONF_USERNAME], self._data[CONF_PASSWORD], self._session
            )
            if code is None:
                await client.start_login()
            else:
                await client.submit_code(code)
            if not self._data[CONF_CONTRACT]:
                contract = await client.fetch_default_contract(allow_login=False)
                key = await self._claim_contract(contract)
                cookies = self._cache.cookies
                self._cache = SessionCache(self.hass, key, self._data[CONF_USERNAME])
                self._cache.cookies = cookies
                self._data = {**self._data, CONF_CONTRACT: contract}
            await client.fetch_readings(self._data[CONF_CONTRACT], allow_login=False)
        except CodeRejected:
            return self._code_form("invalid_code")
        except CodeExpired:
            return self._request_form("expired_code")
        except MFARequired:
            if self._session.waiting:
                if self._entry:
                    await self._cache.save(self._session)
                return self._code_form()
            return self._request_form("expired_code")
        except InvalidAuth:
            return self._credentials_form({"base": "invalid_auth"})
        except ContractError:
            return self._credentials_form({
                "base": "invalid_contract" if self._data[CONF_CONTRACT] else "no_default_contract"
            })
        except TemporaryError:
            if self._session.waiting:
                return self._code_form("cannot_connect")
            if self._session.requires_mfa:
                return self._request_form("cannot_connect")
            return self._credentials_form({"base": "cannot_connect"})
        except LoginProtocolError as err:
            _LOGGER.warning("Portal login validation failed: %s", err)
            return self._credentials_form({"base": "unexpected_login_response"})
        except ProtocolError as err:
            _LOGGER.warning("Portal readings validation failed: %s", err)
            return self._credentials_form({"base": "unexpected_response"})
        finally:
            transport.close()

        if self._session.requires_mfa:
            await self._cache.save(self._session)
        elif self._entry:
            await self._cache.remove()
        if self._entry:
            return self.async_update_reload_and_abort(self._entry, data_updates=self._data)
        self._abort_if_unique_id_configured()
        assert self.unique_id
        return self.async_create_entry(title=f"{NAME} ({self.unique_id[-6:]})", data=self._data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the per-contract alert and cost options."""
        return WaterOptionsFlow()


class WaterOptionsFlow(OptionsFlow):
    """Configure alerts, the optional dated price estimate and the code mailbox."""

    _updated: dict[str, Any]

    async def _finish(self, updated: dict[str, Any], mailbox: bool) -> ConfigFlowResult:
        """Save, or first ask for the mailbox. Disabling it forgets its password."""
        if not mailbox:
            updated.pop(CONF_MAILBOX, None)
            return self.async_create_entry(data=updated)
        self._updated = updated
        return await self.async_step_mailbox()

    async def async_step_mailbox(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check the mailbox before saving it. No code is requested here."""
        saved = self._updated.get(CONF_MAILBOX) or {}
        errors = {}
        if user_input is not None:
            settings = {
                "host": user_input["host"].strip(),
                "port": int(user_input["port"]),
                "username": user_input["username"].strip(),
                "password": user_input.get("password") or saved.get("password", ""),
                "folder": user_input["folder"].strip() or DEFAULT_FOLDER,
                "sender": user_input.get("sender", "").strip(),
                "delete_used": user_input.get("delete_used", False),
            }
            try:
                if not settings["password"]:
                    raise MailboxAuthError("Missing password")
                await self.hass.async_add_executor_job(Mailbox(**settings).mark)
            except MailboxAuthError:
                errors["base"] = "mailbox_auth"
            except MailboxError:
                errors["base"] = "mailbox_connect"
            else:
                return self.async_create_entry(data={**self._updated, CONF_MAILBOX: settings})

        shown = {"host": "imap.gmail.com", "port": DEFAULT_PORT, "username": "",
                 "folder": DEFAULT_FOLDER, "sender": "", "delete_used": False, **saved, **(user_input or {})}
        return self.async_show_form(
            step_id="mailbox",
            data_schema=vol.Schema({
                vol.Required("host", default=shown["host"]): TextSelector(),
                vol.Required("port", default=shown["port"]): NumberSelector(
                    NumberSelectorConfig(min=1, max=65535, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Required("username", default=shown["username"]): TextSelector(),
                # The saved password is never sent back to the browser.
                vol.Optional("password"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Required("folder", default=shown["folder"]): TextSelector(),
                vol.Optional("sender", description={"suggested_value": shown["sender"]}): TextSelector(),
                vol.Required("delete_used", default=shown["delete_used"]): BooleanSelector(),
            }),
            errors=errors,
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save cost options without reloading the integration or the portal."""
        entry = self.config_entry
        options = entry.options
        tariffs = decode_tariffs(options.get(CONF_TARIFFS, []))
        today = dt_util.utcnow().astimezone(PARIS).date()
        errors = {}

        if user_input is not None:
            mailbox = user_input.get(CONF_MAILBOX_ENABLED, CONF_MAILBOX in options)
            updated = {
                **options,
                **{k: user_input.get(k, options.get(k, False)) for k in (BILLING, DEBITS, PROVIDER)},
                CONF_ALERT_PER_DAY: user_input.get(
                    CONF_ALERT_PER_DAY, options.get(CONF_ALERT_PER_DAY, False)
                ),
                CONF_ALERT_THRESHOLD: int(user_input[CONF_ALERT_THRESHOLD]),
                CONF_COST_ENABLED: user_input[CONF_COST_ENABLED],
                CONF_SPREAD_MISSING_DAYS: user_input.get(CONF_SPREAD_MISSING_DAYS, False),
            }
            if not updated[CONF_COST_ENABLED]:
                return await self._finish(updated, mailbox)

            try:
                price = parse_price(user_input[_PRICE_FIELD])
            except InvalidPrice:
                errors[_PRICE_FIELD] = "invalid_price"
            try:
                effective_from = date.fromisoformat(user_input[_EFFECTIVE_DATE_FIELD])
            except (ValueError, TypeError):
                errors[_EFFECTIVE_DATE_FIELD] = "invalid_tariff_date"

            if not errors:
                try:
                    tariffs = set_estimated_tariff(tariffs, Tariff(effective_from, price), today)
                except RetroactiveTariff:
                    errors[_EFFECTIVE_DATE_FIELD] = "retroactive_tariff"
                else:
                    updated[CONF_TARIFFS] = encode_tariffs(tariffs)
                    return await self._finish(updated, mailbox)

        if tariffs:
            price = tariffs[-1].price_per_m3
            effective_from = max(tariffs[-1].effective_from, today + timedelta(days=1))
        else:
            price = DEFAULT_PRICE_PER_M3
            coordinator = getattr(entry, "runtime_data", None)
            effective_from = getattr(coordinator, "first_volume_day", None) or today

        defaults = {
            CONF_ALERT_PER_DAY: options.get(CONF_ALERT_PER_DAY, False),
            CONF_ALERT_THRESHOLD: options.get(CONF_ALERT_THRESHOLD, DEFAULT_ALERT_THRESHOLD),
            CONF_COST_ENABLED: options.get(CONF_COST_ENABLED, False),
            CONF_SPREAD_MISSING_DAYS: options.get(CONF_SPREAD_MISSING_DAYS, False),
            _PRICE_FIELD: float(price),
            _EFFECTIVE_DATE_FIELD: effective_from.isoformat(),
            **(user_input or {}),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ALERT_THRESHOLD, default=defaults[CONF_ALERT_THRESHOLD]
                    ): NumberSelector(NumberSelectorConfig(min=0, step=1, mode=NumberSelectorMode.BOX)),
                    vol.Required(
                        CONF_SPREAD_MISSING_DAYS, default=defaults[CONF_SPREAD_MISSING_DAYS]
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_ALERT_PER_DAY, default=defaults[CONF_ALERT_PER_DAY]
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_COST_ENABLED, default=defaults[CONF_COST_ENABLED]
                    ): BooleanSelector(),
                    vol.Required(_PRICE_FIELD, default=defaults[_PRICE_FIELD]): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            step="any",
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="€/m³",
                        )
                    ),
                    vol.Required(
                        _EFFECTIVE_DATE_FIELD, default=defaults[_EFFECTIVE_DATE_FIELD]
                    ): DateSelector(),
                    **{
                        vol.Required(key, default=defaults.get(key, options.get(key, False))):
                            BooleanSelector()
                        for key in (BILLING, DEBITS, PROVIDER)
                    },
                    vol.Required(
                        CONF_MAILBOX_ENABLED,
                        default=defaults.get(CONF_MAILBOX_ENABLED, CONF_MAILBOX in options),
                    ): BooleanSelector(),
                }
            ),
            errors=errors,
        )
