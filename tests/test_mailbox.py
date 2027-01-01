"""Code extraction and read-only IMAP access. All messages are invented."""

from email.message import EmailMessage
from imaplib import IMAP4
from unittest import TestCase
from unittest.mock import patch

from custom_components.regie_eaux_montpellier import mailbox as module
from custom_components.regie_eaux_montpellier.mailbox import (
    Mailbox, MailboxAuthError, MailboxError, code_from_message, find_code,
)


def mail(text="Votre code : 482913", *, html=None, sender="Régie des eaux <no-reply@example.org>",
         subject="Connexion"):
    message = EmailMessage()
    message["From"], message["Subject"] = sender, subject
    if html is None:
        message.set_content(text)
    else:
        message.set_content(html, subtype="html")
    return message.as_bytes()


class FakeIMAP:
    messages = {}
    refuse = False

    def __init__(self, host, port, ssl_context, timeout):
        assert ssl_context.check_hostname
        self.calls = []
        type(self).last = self

    def login(self, username, password):
        if self.refuse:
            raise IMAP4.error("secret details")

    def logout(self):
        self.calls.append("logout")

    def status(self, folder, names):
        return "OK", [f"{folder} (UIDNEXT {max(self.messages, default=0) + 1})".encode()]

    def response(self, code):
        return code, [b"1"]

    def select(self, folder, readonly=False):
        assert readonly
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            first = int(args[1].split(":")[0])
            found = [n for n in self.messages if n >= first] or [max(self.messages)]
            if len(args) > 2:
                assert args[2] == "FROM"
                found = [n for n in found if args[3].strip('"').encode() in self.messages[n]]
            return "OK", [" ".join(map(str, found)).encode()]
        assert "BODY.PEEK" in args[1]
        return "OK", [(b"header", self.messages[int(args[0])]), b")"]


class FindCodeTest(TestCase):
    def test_supported_layouts(self):
        for text, code in (
            ("Votre code de vérification est 482913.", "482913"),
            ("Votre code:482913", "482913"),
            ("Voici votre code\n\n  482 913  \n\nValable 5 minutes", "482913"),
            ("Code d'activation : A7K9P2", "A7K9P2"),
            ("482913 est votre code de connexion. 34000 Montpellier", "482913"),
            ("Le code demandé le 31/12/2026 à 09:44 est 0427", "0427"),
            ("Code demandé en décembre 2026 : 482913\n0467123456", "482913"),
        ):
            with self.subTest(text=text):
                self.assertEqual(find_code(text), code)

    def test_actual_portal_wording(self):
        """Wording of the January 2027 email, with invented codes."""
        for code in ("AB3DEF", "ABCDEF", "123456", "2027AB"):
            text = (
                "Service des eaux\n\nCher Client,\n\nVoici le code temporaire qui vous sera utile "
                "pour pouvoir vous connecter à votre compte.\n\n"
                f"Votre code est: {code}\nCe code expire le 01/01/2027 à 16:50.\n\n"
                "Votre Conseiller de Clientèle\n"
            )
            html = "".join(f"<p>{line}</p>" for line in text.split("\n")).replace(code, f"<b>{code}</b>")
            sender = "Votre Agence en ligne <no-reply-ael@regiedeseaux.montpellier3m.fr>"
            subject = "Code temporaire d'authentification"
            with self.subTest(code=code):
                self.assertEqual(code_from_message(mail(text, sender=sender, subject=subject)), code)
                self.assertEqual(code_from_message(mail(html=html, sender=sender, subject=subject)), code)
                forwarded = f"Début du message transféré :\n\nDe: {sender}\nObjet: {subject}\n\n{text}"
                self.assertEqual(
                    code_from_message(mail(forwarded, sender="Client <a@example.org>")), code
                )

    def test_no_guess(self):
        for text in (
            "", "Bonjour", "Votre facture 1234567 est disponible", "Code postal 34000",
            "Votre code expire dans 5 minutes", "Appelez le\n0467123456",
        ):
            with self.subTest(text=text):
                self.assertIsNone(find_code(text))


class MessageTest(TestCase):
    def test_html_ignores_styles(self):
        html = ("<html><head><style>.code{color:#123456;width:4000}</style></head><body>"
                "<p>Votre code</p><table><tr><td><b>482913</b></td></tr></table></body></html>")
        self.assertEqual(code_from_message(mail(html=html)), "482913")

    def test_other_senders_are_ignored(self):
        other = mail("Votre code : 111222", sender="Banque <a@example.com>")
        self.assertIsNone(code_from_message(other))
        self.assertIsNone(code_from_message(mail(), "autre@example.org"))
        self.assertEqual(code_from_message(mail(), "No-Reply@example.org"), "482913")

    def test_malformed_message(self):
        self.assertIsNone(code_from_message(b"\xff\x00"))
        code_from_message(
            b"From: regiedeseaux\nContent-Type: text/plain; charset=nope\n\ncode 482913"
        )


class MailboxTest(TestCase):
    def setUp(self):
        self.box = Mailbox("imap.example.org", "user", "password")
        FakeIMAP.messages = {7: mail("Votre code : 111111")}
        FakeIMAP.refuse = False
        patcher = patch.object(module, "IMAP4_SSL", FakeIMAP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_new_messages_are_downloaded(self):
        first = self.box.mark()
        self.assertEqual(first, {'"INBOX"': 8})
        self.assertEqual(self.box.codes_since(first), [])
        self.assertFalse([c for c in FakeIMAP.last.calls if c[0] == "FETCH"])
        FakeIMAP.messages |= {8: mail("Votre code : 222222"), 9: mail("Votre code : 333333")}
        self.assertEqual([f.code for f in self.box.codes_since(first)], ["333333", "222222"])
        self.assertEqual(FakeIMAP.last.calls[-1], "logout")

    def test_other_senders_are_never_downloaded(self):
        box = Mailbox("imap.example.org", "user", "password", sender="ael@regiedeseaux.example")
        FakeIMAP.messages |= {
            8: mail("Votre code : 222222", sender="Agence <ael@regiedeseaux.example>"),
            9: mail("Votre code : 999999", sender="Banque <a@example.com>"),
        }
        self.assertEqual([f.code for f in box.codes_since({"INBOX": 8})], ["222222"])
        self.assertEqual([c[1] for c in FakeIMAP.last.calls if c[0] == "FETCH"], ["8"])

    def test_sender_is_quoted(self):
        box = Mailbox("h", "u", "p", sender='a"b\\c')
        self.assertEqual(box._criteria(5), ["UID", "5:*", "FROM", '"a\\"b\\\\c"'])
        for sender in ("", "Régie", "a\r\nb"):
            self.assertEqual(Mailbox("h", "u", "p", sender=sender)._criteria(5), ["UID", "5:*"])

    def test_errors_hide_details(self):
        FakeIMAP.refuse = True
        with self.assertRaises(MailboxAuthError) as raised:
            self.box.mark()
        self.assertNotIn("secret", str(raised.exception))
        self.assertNotIn("password", repr(self.box))
        with patch.object(module, "IMAP4_SSL", side_effect=OSError), self.assertRaises(MailboxError):
            self.box.mark()


class FolderTest(TestCase):
    def find(self, kind, *rows):
        class Connection:
            def list(self):
                return "OK", list(rows)

        return module._find_folder(Connection(), kind)

    def test_announced_folder_wins(self):
        rows = (b'(\\HasNoChildren) "/" "Spam"', b'(\\HasNoChildren \\Junk) "/" "Ind&AOk-sirables"', None)
        self.assertEqual(self.find(module._JUNK, *rows), '"Ind&AOk-sirables"')

    def test_known_names(self):
        rows = (b'(\\HasChildren) "." INBOX', b'() "." INBOX.Junk', b'() "/" QUARANTAINE', b'() NIL "Trash"')
        self.assertEqual(self.find(module._JUNK, *rows), "INBOX.Junk")
        self.assertEqual(self.find(module._JUNK, *rows[2:]), "QUARANTAINE")
        self.assertEqual(self.find(module._TRASH, *rows), '"Trash"')
        self.assertIsNone(self.find(module._TRASH, *rows[:3]))
