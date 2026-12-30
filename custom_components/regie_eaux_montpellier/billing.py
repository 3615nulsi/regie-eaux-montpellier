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
FIELDS = {
    "balance": ("account_balance",),
    "invoice": ("invoice_total", "invoice_date", "invoice_due"),
    "payment": ("payment_total", "payment_date"),
    "forecast": ("invoice_month",),
    "schedule": ("debit_total", "debit_date"),
}
MONTHS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()


def enabled(options, source):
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
            amount = row.get("montantEcheance", row.get("montant"))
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
