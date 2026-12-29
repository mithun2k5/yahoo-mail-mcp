"""Every mail tool against a fake Yahoo mailbox. No account and no network needed.
Run: python -m unittest discover -s tests -v"""
import os, re, sys, tempfile, unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="yahoo mcp ")              # a path with a space, on purpose
os.environ.update(YAHOO_MCP_DIR=TMP, YAHOO_EMAIL="test@yahoo.com", YAHOO_APP_PASSWORD="abcd efgh ijkl mnop")
import server  # noqa: E402


def make(sender, subject, date, body="Hello"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = sender, "test@yahoo.com", subject, date
    m["Message-ID"] = f"<{abs(hash(subject))}@example.com>"
    m.set_content(body)
    return m.as_bytes()


class Box:
    """One shared fake account."""
    def reset(self):
        self.boxes = {n: {} for n in ("INBOX", "Trash", "Sent", "Draft", "Archive", "Bulk")}
        self.logins, self.sent, self.next = [], [], 100
        for a in (("Shop <news@shop.com>", "Sale \u20ac50 \u2013 today", "Mon, 05 Jan 2026 10:00:00 +0000"),
                  ("Shop <news@shop.com>", "More sales", "Tue, 06 Jan 2026 10:00:00 +0000"),
                  ("Sarah <sarah@example.com>", "Monday meeting", "Wed, 07 Jan 2026 10:00:00 +0000"),
                  ("Old <old@example.com>", "Broken clock", "Sat, 01 Jan 1955 00:00:00 +0000"),
                  ("Bad <bad@example.com>", "No real date", "not a date")):
            self.add("INBOX", make(*a))

    def add(self, box, raw, flags=()):
        self.next += 1
        self.boxes[box][self.next] = [raw, set(flags)]


BOX = Box()


class FakeIMAP:
    def __init__(self, host, port, ssl_context=None):
        self.state, self.box = "NONAUTH", None

    def login(self, user, pw):
        BOX.logins.append((user, pw)); self.state = "AUTH"

    def select(self, name, readonly=False):
        name = name.strip('"')
        if name not in BOX.boxes:
            return "NO", [b"no such mailbox"]
        self.box, self.ro, self.state = name, readonly, "SELECTED"
        return "OK", [b"1"]

    def list(self):
        role = {"Trash": r"\Trash", "Sent": r"\Sent", "Draft": r"\Drafts", "Bulk": r"\Junk", "Archive": r"\Archive"}
        return "OK", [f'({role.get(n, "")}) "/" "{n}"'.encode() for n in BOX.boxes]

    def status(self, name, what):
        return "OK", [f'{name} (UIDVALIDITY 7 MESSAGES {len(BOX.boxes[name.strip(chr(34))])})'.encode()]

    def append(self, name, flags, date, raw):
        BOX.add(name.strip('"'), raw, (flags or "").strip("()").split()); return "OK", [b""]

    def create(self, name):
        BOX.boxes[name.strip('"')] = {}; return "OK", [b""]

    def expunge(self):
        b = BOX.boxes[self.box]
        for u in [u for u, m in b.items() if r"\Deleted" in m[1]]:
            del b[u]
        return "OK", [b""]

    def close(self): self.state = "AUTH"
    def logout(self): self.state = "LOGOUT"

    def uid(self, cmd, *a):
        b = BOX.boxes[self.box]
        if cmd == "SEARCH":
            a = [x for x in a if x is not None]
            text = " ".join(a)
            hits = sorted(b)
            if a[0] == "UID":
                want = {int(x) for x in a[1].split(",")}; hits = [u for u in hits if u in want]
            elif text.startswith("UID "):
                lo = int(re.match(r"UID (\d+):\*", text)[1]); hits = [u for u in hits if u >= lo]
            elif a[0] in ("SEEN", "FLAGGED"):
                hits = [u for u in hits if "\\" + a[0].capitalize() in b[u][1]]
            elif a[0] == "HEADER":
                hits = [u for u in hits if a[2].strip('"').encode() in b[u][0]]
            elif a[0] == "BODY":
                hits = [u for u in hits if a[1].strip('"').encode() in b[u][0]]
            return "OK", [" ".join(map(str, hits)).encode()]
        uids = [int(x) for x in a[0].split(",")]
        if cmd == "FETCH":
            out = []
            for i, u in enumerate(uids, 1):
                if u in b:
                    raw, fl = b[u]
                    out += [(f'{i} (UID {u} FLAGS ({" ".join(sorted(fl))}) RFC822.SIZE {len(raw)} INTERNALDATE "05-Jan-2026 10:00:00 +0000" BODY[] {{{len(raw)}}}'.encode(), raw), b")"]
            return "OK", out
        assert not self.ro, f"{cmd} on a read-only mailbox"
        if cmd == "STORE":
            fl = set(a[2].strip("()").split())
            for u in uids:
                b[u][1] = b[u][1] | fl if a[1][0] == "+" else b[u][1] - fl
        elif cmd == "MOVE":
            for u in uids:
                BOX.boxes[a[1].strip('"')][u] = b.pop(u)
        return "OK", [b""]


class FakeSMTP:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def login(self, u, p): BOX.logins.append((u, p))
    def send_message(self, m): BOX.sent.append(m)


class MailTools(unittest.TestCase):
    def setUp(self):
        BOX.reset()
        for f in Path(TMP).glob("index.db*"):
            f.unlink()                                   # fails on Windows if a connection leaked
        for t in (mock.patch("imaplib.IMAP4_SSL", FakeIMAP), mock.patch("smtplib.SMTP_SSL", FakeSMTP)):
            t.start(); self.addCleanup(t.stop)

    def sync(self): return server.mail_sync()
    def find(self, **k):
        out = server.mail_search(**k); m = re.search(r"cs_\w+", out)
        return out, m[0] if m else ""

    def test_status_and_password_spaces(self):
        out = server.mail_status()
        self.assertIn("connected", out); self.assertNotIn("FAILED", out)
        self.assertEqual(BOX.logins[0], ("test@yahoo.com", "abcdefghijklmnop"))

    def test_folders(self):
        self.assertIn("Bulk  [junk]", server.mail_folders())

    def test_sync_with_broken_dates(self):
        self.assertIn("indexed 5 new", self.sync())
        self.assertIn("no new messages", self.sync())
        self.assertIn("1955-01-01", self.find(sender="old@")[0])

    def test_deep_sync_adds_older_mail_after_a_normal_sync(self):
        self.sync(); oldest = min(BOX.boxes["INBOX"])
        conn = server.db(); conn.execute("DELETE FROM messages WHERE uid=?", (oldest,)); conn.commit(); conn.close()
        with mock.patch.object(server, "search_windowed", return_value=sorted(BOX.boxes["INBOX"])):
            self.assertIn("indexed 1 new", server.mail_sync(deep=True))

    def test_search_and_read_unicode(self):
        self.sync(); out, _ = self.find(sender="shop")
        self.assertIn("2 message(s) matched", out); self.assertIn("\u20ac50", out)
        uid = int(re.search(r"uid=(\d+)", out)[1])
        self.assertIn("Hello", server.mail_read(uid))

    def test_mark(self):
        self.sync(); _, cs = self.find(sender="shop")
        self.assertIn("Marked 2/2", server.mail_mark("read", cs))
        self.assertEqual(sum(r"\Seen" in m[1] for m in BOX.boxes["INBOX"].values()), 2)

    def test_move(self):
        self.sync(); _, cs = self.find(sender="sarah")
        self.assertIn("Moved 1/1", server.mail_move("archive", cs))
        self.assertEqual(len(BOX.boxes["Archive"]), 1)

    def test_delete_needs_confirmation(self):
        self.sync(); _, cs = self.find(sender="shop")
        out = server.mail_delete(cs); self.assertIn("nothing has been deleted", out)
        self.assertEqual(len(BOX.boxes["INBOX"]), 5)
        tok = re.search(r"tok_\w+", out)[0]
        self.assertIn("2/2", server.mail_delete(confirm_token=tok))
        self.assertEqual((len(BOX.boxes["INBOX"]), len(BOX.boxes["Trash"])), (3, 2))
        self.assertIn("already used", server.mail_delete(confirm_token=tok))
        self.assertIn("delete:trash", server.mail_audit())

    def test_send_needs_confirmation(self):
        out = server.mail_send("a@example.com", "Hi", "Caf\u00e9"); self.assertEqual(BOX.sent, [])
        self.assertIn("Sent to", server.mail_send("", confirm_token=re.search(r"tok_\w+", out)[0]))
        self.assertEqual(BOX.sent[0]["To"], "a@example.com"); self.assertEqual(len(BOX.boxes["Sent"]), 1)

    def test_draft(self):
        out = server.mail_send("a@example.com", "Later", "x", draft_only=True)
        self.assertIn("Draft saved", server.mail_send("", confirm_token=re.search(r"tok_\w+", out)[0]))
        self.assertEqual((len(BOX.boxes["Draft"]), BOX.sent), (1, []))


if __name__ == "__main__":
    unittest.main()
