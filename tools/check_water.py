"""Check water fields locally. No credentials, account IDs or contact data in output."""
import asyncio
from getpass import getpass
import re
from sys import stdin

from .check_portal import MontpellierClient, TerminalTransport
from custom_components.regie_eaux_montpellier.api import (
    CONSUMPTION, LOGIN, GENERATE_TOKEN, PORTAL_APP, PortalError, TemporaryError,
)
from custom_components.regie_eaux_montpellier.billing import normalize


def describe(row):
    if not isinstance(row, dict):
        print(type(row).__name__)
        return False
    found = False
    for key, value in row.items():
        if not re.fullmatch(r"[a-zA-Z_]{1,48}", key):
            continue
        if not re.search("type|nature|reel|estim|qualit|origine|code|statut|etat|actif|active|seuil|dateReleve", key, re.I):
            continue
        label = type(value).__name__
        if isinstance(value, bool):
            label = str(value)
        if isinstance(value, str) and value.casefold() in (
            "réel","reel","estimé","estime","réelle","estimée","r","e","releve","relevé"
        ):
            label = value
            found = True
        print(key, label)
    return found


class CheckTransport(TerminalTransport):
    latest = None

    async def request(self, method, path, **kwargs):
        stage = {"/":"Accueil", PORTAL_APP:"Application", GENERATE_TOKEN:"Session",
                 LOGIN:"Connexion", "/webapi/Alerte/listeAlertes":"Alertes"}.get(path,"Données")
        if path.startswith(CONSUMPTION):
            stage = "Relevés"
        print(stage, end=" ", flush=True)
        response = await super().request(method, path, **kwargs)
        print("HTTP", response.status)
        if path.startswith(CONSUMPTION) and isinstance(response.body,dict):
            rows = response.body.get("resultats")
            if rows:
                self.latest = max(rows, key=lambda x:x.get("dateReleve") or "")
        if "/listeConsommationsInstanceAlerteChart/" in path and isinstance(response.body,dict):
            rows = response.body.get("consommations") or []
            if rows and self.latest:
                row = rows[-1]
                print("Correspondance date",row.get("dateReleve")==self.latest.get("dateReleve"))
                print("Correspondance index",row.get("valeurIndex")==self.latest.get("valeurIndex"))
                describe(row)
        return response


async def check():
    if not stdin.isatty():
        return 1
    user = getpass("Identifiant masqué : ").strip()
    password = getpass("Mot de passe masqué : ")
    contract = getpass("Numéro de contrat masqué : ").strip()
    if not all((user,password,contract)):
        return 1
    transport = CheckTransport()
    client = MontpellierClient(transport,user,password)
    readings = await client.fetch_readings(contract)

    for source in ("alerts","average"):
        try:
            raw = await client.fetch_summary(contract,source)
            if source == "alerts" and isinstance(raw,list):
                for row in raw:
                    if isinstance(row,dict) and row.get("codeTypeAlarme")=="AC":
                        status = row.get("statutAlerte")
                        print("Statut", status if status in ("ACTIVE","DESACTIVE") else "autre")
            values = normalize(source,raw,contract)
            print(source, sorted(values))
            if source == "average" and values:
                print("Unité plausible en m3/j", float(values["provider_average"]) < 10000)
        except TemporaryError:
            raise
        except (ValueError,TypeError,ArithmeticError,PortalError) as exc:
            print(source,type(exc).__name__)
    if readings:
        latest = readings[-1]
        print("Graphique", await client.fetch_kind(contract, latest))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(check()))
    except Exception as exc:
        print("Vérification interrompue",type(exc).__name__)
        raise SystemExit(1)
