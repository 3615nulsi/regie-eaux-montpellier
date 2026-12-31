"""One interactive sign-in, followed by two read-only requests without relogin."""

import asyncio
from datetime import datetime, timezone
from getpass import getpass
from sys import stdin

from custom_components.regie_eaux_montpellier.api import (
    MFARequired, MontpellierClient, PortalError,
)
from .check_portal import TerminalTransport


async def check(username, password, contract):
    transport = TerminalTransport()
    client = MontpellierClient(transport, username, password)
    try:
        await client.start_login()
    except MFARequired:
        print("Code demandé par la Régie")
        code = getpass("Code reçu par mail (masqué) : ")
        transport = TerminalTransport(transport.cookies)
        client = MontpellierClient(transport, username, password, client.session)
        await client.submit_code(code)
        del code
        print("Validation du code OK")
    else:
        print("Connexion sans code")
    expires = client.session.expires
    if expires:
        minutes = (expires - datetime.now(timezone.utc)).total_seconds() / 60
        print(f"Durée annoncée : {minutes:.0f} min")
    else:
        print("Durée annoncée : indéterminée")
    await client.fetch_readings(contract, allow_login=False)
    print("Première lecture OK")
    resumed = MontpellierClient(
        TerminalTransport(transport.cookies), username, password, client.session
    )
    await resumed.fetch_readings(contract, allow_login=False)
    print("Reprise avec cookies OK")


def main():
    if not stdin.isatty():
        return 1
    try:
        username = getpass("Identifiant masqué : ").strip()
        password = getpass("Mot de passe masqué : ")
        contract = getpass("Numéro de contrat masqué : ").strip()
        if not all((username, password, contract)):
            return 1
        asyncio.run(check(username, password, contract))
    except PortalError as err:
        print("Interruption :", type(err).__name__)
        return 1
    except (KeyboardInterrupt, EOFError, Exception):
        print("Test interrompu.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
