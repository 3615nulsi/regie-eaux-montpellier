"""Local read-only schema check. Never print account values or credentials."""

import asyncio
import re
from getpass import getpass
from sys import stdin

from .check_portal import MontpellierClient, PortalError, TerminalTransport
from custom_components.regie_eaux_montpellier.billing import PATHS


def describe(value):
    kind = type(value).__name__
    if isinstance(value, list) and value:
        return "list " + describe(value[0])
    if isinstance(value, dict):
        return "dict " + " ".join(
            key + "=" + type(item).__name__ for key, item in value.items()
            if re.fullmatch(r"(?:date|montant|solde|statut|etat|annul|paye|prelev)[a-zA-Z_]{0,40}", key, re.I)
        )
    return kind


async def check():
    if not stdin.isatty():
        return 1
    user = getpass("Identifiant masqué : ").strip()
    password = getpass("Mot de passe masqué : ")
    contract = getpass("Numéro de contrat masqué : ").strip()
    if not all((user, password, contract)):
        return 1
    client = MontpellierClient(TerminalTransport(), user, password)
    try:
        await client.fetch_readings(contract)
        for key in PATHS:
            try:
                payload = await client.fetch_summary(contract, key)
            except PortalError as exc:
                print(key, str(exc))
                if hasattr(exc, "retry_after"):
                    break
            else:
                print(key, describe(payload))
    except Exception:
        print("Contrôle interrompu. Aucune donnée du compte affichée.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(check()))
