"""Read-only contract summaries. No account identifiers in normalized results."""

import json
import re
from datetime import date, datetime
from decimal import Decimal

from .history import PARIS

PATHS = {
    "balance": "Facturation/soldeComptableContratAbonnement",
    "invoice": "TableauDeBord/derniereFacture",
    "payment": "TableauDeBord/dernierReglement",
    "forecast": "TableauDeBord/moisPrevisionProchaineFacture",
    "schedule": "Prelevement/listeEcheanciers",
    "average": "TableauDeBord/derniereStatistiqueConsommation",
}


def unpack(text):
    """Allow plain strings for the two scalar endpoints."""
    if isinstance(text, str):
        try:
            text = json.loads(text, parse_float=Decimal)
        except json.JSONDecodeError:
            text = text.strip()
    if isinstance(text, dict) and 'data' in text and not (
        {'numeroContrat', 'numeroContratAbonnement'} & text.keys()
    ):
        return text['data']
    return text


BILLING = "billing_enabled"
DEBITS = "debits_enabled"
PROVIDER = "provider_enabled"
FIELDS = {
    "reading_kind": ("reading_kind",),
    "average": ("provider_average",),
    "alerts": ("provider_threshold",),
    "balance": ("account_balance",),
    "invoice": ("invoice_total", "invoice_date", "invoice_due"),
    "payment": ("payment_total", "payment_date"),
    "forecast": ("invoice_month",),
    "schedule": ("debit_total", "debit_date"),
}
MONTHS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()


def enabled(options, source):
    if source in ("average", "alerts", "reading_kind"):
        return options.get(PROVIDER, False)
    return options.get(DEBITS if source == "schedule" else BILLING, False)


def money(value):
    """Reject ambiguous separators, booleans, non-finite numbers and sub-cent values."""
    raw = str(value).strip().removesuffix("€").strip().replace("−", "-")
    if not re.fullmatch(r"[+-]?\s*(?:[0-9]{1,12}|[0-9]{1,3}(?:[ \xa0\u202f][0-9]{3}){1,3})(?:[.,][0-9]{1,2}0*)?", raw):
        raise ValueError("Invalid amount")
    return str(Decimal("".join(raw.split()).replace(",", ".")).quantize(Decimal("0.01")))


def day(raw):
    if not isinstance(raw, str):
        raise ValueError("Invalid date")
    if re.fullmatch(r"[0-9]{2}/[0-9]{2}/[0-9]{4}", raw):
        return date.fromisoformat("-".join(reversed(raw.split("/")))).isoformat()
    value = datetime.fromisoformat(raw)
    if value.tzinfo:
        value = value.astimezone(PARIS)
    return value.date().isoformat()


def verify(row, contract):
    if not isinstance(row, dict):
        raise ValueError("Invalid row")
    for field in ("numeroContrat", "numeroContratAbonnement"):
        if field in row and str(row[field]) != contract:
            raise ValueError("Contract mismatch")


def normalize(source, payload, contract):
    """Keep only validated local dates and decimal amounts in the private cache."""
    if payload is None or payload == [] or payload == "":
        return {}
    if source == "average":
        verify(payload, contract)
        average = Decimal(str(payload.get("moyenneJour")))
        if not average.is_finite() or not 0 <= average <= 1000000:
            raise ValueError("Invalid daily consumption")
        start, end = day(payload.get("du")), day(payload.get("au"))
        if start > end:
            raise ValueError("Inverted period")
        return {"provider_average": str(average * 1000), "period_start": start, "period_end": end}
    if source == "alerts":
        if not isinstance(payload, list):
            raise ValueError("Invalid alert list")
        for row in payload:
            verify(row, contract)
            if not isinstance(row.get("codeTypeAlarme"), str):
                raise ValueError("Unidentified service")
        ac = [r for r in payload if r["codeTypeAlarme"] == "AC"]
        if not ac:
            return {"provider_alert": False}
        if len(ac) != 1:
            raise ValueError("Ambiguous alert")
        status = ac[0].get("statutAlerte")
        result = {"provider_alert": {"ACTIVE": True, "DESACTIVE": False}.get(status)}
        threshold = ac[0].get("valeurSeuilEnLitre")
        if threshold is not None:
            litres = Decimal(str(threshold))
            if not litres.is_finite() or not 0 <= litres <= 1000000000:
                raise ValueError("Invalid threshold")
            result["provider_threshold"] = str(litres)
        return result
    if source == "balance":
        return {"account_balance": money(payload)}
    if source == "forecast":
        parts = str(payload).lower().split()
        if len(parts) != 2 or parts[0] not in MONTHS or not re.fullmatch("20[0-9]{2}", parts[1]):
            raise ValueError("Invalid forecast")
        return {"invoice_month": " ".join(parts).capitalize()}
    if source == "schedule":
        if not isinstance(payload, list):
            raise ValueError("Invalid schedule")
        rows = {}
        for row in payload:
            verify(row, contract)
            if any(row.get(k) is True for k in ("annule", "annulee", "paye", "payee", "reglee")):
                continue
            status = str(row.get("statut") or row.get("etat") or "").strip().casefold()
            if status in ("annulé", "annulée", "annule", "annulee", "payé", "payée",
                          "réglé", "réglée", "preleve", "prélevé", "prélevée"):
                continue
            if status not in ("", "à venir", "a venir", "prévu", "prévue", "en attente"):
                raise ValueError("Unknown debit status")
            when = day(row.get("dateEcheance"))
            amount = row.get("montantTtcEcheance")
            amount = money(amount) if amount is not None else None
            if when in rows and rows[when] != amount:
                raise ValueError("Ambiguous debit")
            rows[when] = amount
        return rows
    verify(payload, contract)
    if source == "invoice":
        values = {"invoice_total": money(payload.get("montantTTCFacture")),
                  "invoice_date": day(payload.get("dateFacture"))}
        if payload.get("soldeFactureClient") is not None:
            values["invoice_due"] = money(payload["soldeFactureClient"])
        return values
    if source == "payment":
        return {"payment_total": money(payload.get("montantTtc")),
                "payment_date": day(payload.get("dateReglement"))}
    raise ValueError("Unknown summary")


def snapshot(source, rows, today):
    if source != "schedule":
        return rows
    next_day = min((key for key in rows if key >= today.isoformat()), default=None)
    return {"debit_date": next_day, "debit_total": rows.get(next_day)}
