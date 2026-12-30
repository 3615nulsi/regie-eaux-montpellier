"""Contract parsing uses synthetic examples only."""

from datetime import date
from unittest import TestCase, IsolatedAsyncioTestCase

from custom_components.regie_eaux_montpellier.billing import (
    money, normalize, snapshot, unpack,
)


class BillingTests(TestCase):
    def test_signed_balance(self):
        for raw, expected in [('"−12,51"', '-12.51'), ('+1 200,50 €', '1200.50'),
                              ('0', '0.00'), ('0.40', '0.40')]:
            self.assertEqual(normalize("balance", unpack(raw), "TEST")["account_balance"], expected)
        for raw in [True, "NaN", "1.222", "10 0", "error", None]:
            with self.assertRaises(ValueError):
                money(raw)

    def test_missing_and_zero(self):
        row = dict(dateFacture="2025-02-01", montantTTCFacture=7)
        self.assertNotIn("invoice_due", normalize("invoice", row, "TEST"))
        row.update(soldeFactureClient=0)
        self.assertEqual(normalize("invoice", row, "TEST")["invoice_due"], "0.00")
        self.assertEqual(normalize("invoice", None, "TEST"), {})

    def test_contract(self):
        with self.assertRaises(ValueError):
            normalize("payment", dict(numeroContrat="OTHER", dateReglement="2025-01-01",
                                      montantTtc=4), "TEST")

    def test_payment_paris(self):
        row = dict(dateReglement="2024-12-31T23:00:00Z", montantTtc=8, contact="omitted")
        self.assertEqual(normalize("payment", row, "TEST"),
                         {"payment_date": "2025-01-01", "payment_total": "8.00"})

    def test_month(self):
        self.assertEqual(normalize("forecast", unpack('Mai 2028'), "TEST"), {"invoice_month":"Mai 2028"})
        with self.assertRaises(ValueError):
            normalize("forecast", "<html>Oops</html>", "TEST")

    def test_next(self):
        rows = normalize("schedule", [
            dict(dateEcheance="2025-03-03", montantTtcEcheance=18),
            dict(dateEcheance="01/02/2025", montantTtcEcheance=17),
            dict(dateEcheance="2025-01-05", montantTtcEcheance=9, annulee=True),
            dict(dateEcheance="2025-01-02", montantTtcEcheance=9, statut="payé"),
            dict(dateEcheance="2024-12-31", montantTtcEcheance=9),
        ], "TEST")
        for day, expected in [(date(2025,1,1),"17.00"), (date(2025,2,1),"17.00"),
                              (date(2025,2,2),"18.00"), (date(2025,4,1),None)]:
            self.assertEqual(snapshot("schedule", rows, day)["debit_total"], expected)

    def test_missing_amount(self):
        rows = normalize("schedule", [dict(dateEcheance="2025-03-03")], "TEST")
        self.assertIsNone(snapshot("schedule", rows, date(2025,1,1))["debit_total"])


class TransportTests(IsolatedAsyncioTestCase):
    async def test_optional_reads(self):
        from unittest.mock import AsyncMock
        from custom_components.regie_eaux_montpellier.api import (
            MontpellierClient, ProtocolError, Response, TemporaryError,
        )

        transport = AsyncMock()
        client = MontpellierClient(transport, "test", "example")
        with self.assertRaises(ProtocolError):
            await client.fetch_summary("TEST", "balance")
        client._token = "test-session"
        transport.request.side_effect = [
            Response(200, {}, "+12,00"),
            Response(200, {}, '[{"dateEcheance":"2025-03-03","montantTtcEcheance":7.10}]'),
            Response(429, {"Retry-After": "123"}, None),
        ]
        self.assertEqual(await client.fetch_summary("TEST", "balance"), "+12,00")
        rows = await client.fetch_summary("TEST", "schedule")
        self.assertEqual(normalize("schedule", rows, "TEST"), {"2025-03-03":"7.10"})
        with self.assertRaises(TemporaryError) as err:
            await client.fetch_summary("TEST", "forecast")
        self.assertEqual(err.exception.retry_after, 123)
        for call in transport.request.await_args_list:
            self.assertEqual(call.args[0], "GET")
            self.assertTrue(call.args[1].endswith("/TEST"))
            self.assertTrue(call.kwargs["read_text"])
            self.assertEqual(call.kwargs["headers"]["Token"], "test-session")
