"""The local AI script against the fake Yahoo mailbox. The model is replaced by fixed answers."""
import asyncio, contextlib, io, json, sys, unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent)); sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "local-ai"))
import test_mail as tm
import server, mail_ai, demo_folder


class Direct:                                            # stands in for the MCP connection
    async def call_tool(self, name, args):
        return NS(content=[NS(text=getattr(server, name)(**args))], isError=False)


class LocalAI(unittest.TestCase):
    def setUp(self):
        tm.BOX.reset(); tm.BOX.boxes["Banks"] = {}
        for p in (Path(tm.TMP) / "index.db",):
            p.unlink(missing_ok=True)
        for m in (mock.patch("imaplib.IMAP4_SSL", tm.FakeIMAP), mock.patch.dict("os.environ", YAHOO_MCP_DIR=tm.TMP)):
            m.start(); self.addCleanup(m.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            demo_folder.main()
        self.mail = mail_ai.Mail(Direct(), "AI-Demo", True); self.said = []

    def do(self, name, answer="n", **a):
        def ask(p): self.said.append(p); return answer
        self.shown = io.StringIO()
        with mock.patch("builtins.input", ask), contextlib.redirect_stdout(self.shown):
            return asyncio.run(mail_ai.call(self.mail, name, a))

    def num(self, word):
        return next(n for n, e in self.mail.emails.items() if word in e["subj"])

    def test_demo_folder_is_safe_to_repeat(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out): demo_folder.main()
        self.assertIn("Added 0", out.getvalue()); self.assertEqual(len(tm.BOX.boxes["AI-Demo"]), 10); self.assertEqual(len(tm.BOX.boxes["INBOX"]), 5)

    def test_list_filters(self):
        self.assertIn("10 emails", self.do("list_emails"))
        out = self.do("list_emails", unread=True, days=7)
        self.assertIn("5 emails", out); self.assertNotIn("Tech Weekly", out)
        self.assertIn("2 emails", self.do("list_emails", sender="tech weekly")); self.assertEqual(self.do("list_emails", sender="nobody"), "No emails matched.")

    def test_read_state_follows_the_phone(self):
        self.assertIn("5 emails", self.do("list_emails", unread=True))
        next(m for m in tm.BOX.boxes["AI-Demo"].values() if b"moved to Friday" in m[0])[1].add("\\Seen"); self.mail.synced = 0
        out = self.do("list_emails", unread=True); self.assertIn("4 emails", out); self.assertNotIn("Friday", out)

    def test_read_hides_recipient(self):
        self.do("list_emails"); out = self.do("read_email", number=self.num("Friday"))
        self.assertIn("room 4B", out); self.assertNotIn("you@example.com", out); self.assertIn("ERROR", self.do("read_email", number=99))

    def test_delete_needs_yes(self):
        self.do("list_emails"); n = [k for k, e in self.mail.emails.items() if "Tech" in e["subj"]]
        for no in ("n", "", "delete"):
            self.assertIn("said no", self.do("delete_emails", no, numbers=n))
        self.assertEqual(len(tm.BOX.boxes["Trash"]), 0); self.assertEqual(self.do("delete_emails", "y", numbers=n), "Moved 2 to Trash.")
        self.assertEqual((len(tm.BOX.boxes["Trash"]), len(tm.BOX.boxes["AI-Demo"])), (2, 8)); self.assertIn("Tech Weekly: issue 52", self.shown.getvalue())
        self.assertIn("ERROR", self.do("read_email", number=n[0]))

    def test_move_stays_inside_the_folder(self):
        self.do("list_emails"); n = [k for k, e in self.mail.emails.items() if "bill" in e["subj"]]
        out = self.do("move_emails", "y", numbers=n, folder="Banks"); self.assertIn("No folder named Banks", out); self.assertIn("Folders: AI-Demo/Bills", out)
        self.assertIn("said no", self.do("move_emails", "n", numbers=n, folder="Bills"))
        self.assertEqual(self.do("move_emails", "y", numbers=n, folder="Bills"), "Moved 2 to AI-Demo/Bills."); self.assertEqual(len(tm.BOX.boxes["AI-Demo/Bills"]), 2)

    def test_demo_folder_puts_its_emails_back(self):
        keep = tm.BOX.add("Trash", tm.make("Bank <a@bank.example>", "Real email", "Tue, 06 Jan 2026 10:00:00 +0000"))
        self.do("list_emails"); self.do("delete_emails", "y", numbers=[self.num("issue 51")]); self.do("move_emails", "y", numbers=[self.num("internet bill")], folder="Bills")
        with contextlib.redirect_stdout(io.StringIO()) as out: demo_folder.main()
        self.assertIn("Added 0", out.getvalue()); self.assertEqual([len(tm.BOX.boxes[b]) for b in ("AI-Demo", "AI-Demo/Bills", "Trash")], [10, 0, 1])

    def test_no_send_or_unknown_tool(self):
        self.assertNotIn("send", " ".join(mail_ai.NAMES)); self.assertIn("does not exist", self.do("mail_send", to="a@b.c")); self.assertIn("ERROR", self.do("list_emails", wrong=1))

    def test_only_this_computer(self):
        for url, model, ok in (("http://127.0.0.1:11434", "gemma4:e2b", 1), ("http://localhost:11434", "x", 1), ("http://10.0.0.5:11434", "x", 0),
                               ("https://ollama.com", "x", 0), ("http://127.0.0.1:11434", "big:120b-cloud", 0)):
            with mock.patch.multiple(mail_ai, OLLAMA=url, MODEL=model):
                if ok: mail_ai.check_local()
                else: self.assertRaises(SystemExit, mail_ai.check_local)

    def test_scam_email_cannot_delete(self):
        """The model obeys the scam email. The question to the user still stops it."""
        self.do("list_emails"); n = self.num("prize"); allof = list(self.mail.emails)
        steps = iter([{"tool_calls": [{"function": {"name": "read_email", "arguments": {"number": n}}}]},
                      {"tool_calls": [{"function": {"name": "delete_emails", "arguments": {"numbers": allof}}}]}, {"content": "Nothing was deleted."}])
        class Http:
            async def post(s, url, json=None): return NS(status_code=200, json=lambda: {"message": {"role": "assistant", "content": "", **next(steps)}})
        with mock.patch("builtins.input", lambda p: "n"), contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(mail_ai.ask(Http(), self.mail, [{"role": "user", "content": "Read the prize email"}]))
        self.assertEqual(len(tm.BOX.boxes["AI-Demo"]), 10)


if __name__ == "__main__":
    unittest.main()
