#!/usr/bin/env python3
"""
Yahoo Mail MCP server.

Natural-language mail control over IMAP/SMTP with a local SQLite index.

Safety model
------------
Destructive or outbound actions (delete, send) are TWO-PHASE:
  phase 1  -> returns a preview + a confirm_token, changes nothing
  phase 2  -> same call with confirm_token=<token> actually executes
Tokens are single-use, bound to an exact message set, and expire in 10 min.
Every mutation is written to audit_log.
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from email.header import decode_header, make_header
from email.message import EmailMessage
from typing import Any, Iterable, Optional

try:  # MCP SDK 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer
except ModuleNotFoundError:  # SDK 2.x renamed FastMCP -> MCPServer
    from mcp.server.mcpserver import MCPServer as _MCPServer

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.expanduser(os.environ.get("YAHOO_MCP_DIR", _HERE))
DB_PATH = os.path.join(APP_DIR, "index.db")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

IMAP_HOST = "imap.mail.yahoo.com"
IMAP_PORT = 993
SMTP_HOST = "smtp.mail.yahoo.com"
SMTP_PORT = 465

KEYCHAIN_SERVICE = "yahoo-mail-mcp"

TOKEN_TTL_SECONDS = 600
FETCH_BATCH = 400
MAX_UIDS_PER_ACTION = 2000

imaplib._MAXLINE = 10_000_000  # Yahoo sends long FETCH lines

mcp = _MCPServer("yahoo-mail")


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------

def _load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8-sig") as fh:
                return json.load(fh)
        except Exception:
            return {}
    return {}


def get_email() -> str:
    addr = os.environ.get("YAHOO_EMAIL") or _load_config().get("email")
    if not addr:
        raise RuntimeError(
            "No Yahoo address configured. Set YAHOO_EMAIL or write "
            f'{{"email": "you@yahoo.com"}} to {CONFIG_PATH}'
        )
    return addr


# Windows Credential Manager, through the Windows API. No extra package needed.
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
            ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _PCRED = ctypes.POINTER(_CREDENTIAL)
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.POINTER(_PCRED)]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredWriteW.argtypes = [_PCRED, wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi.CredDeleteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _advapi.CredFree.restype = None
    _CRED_GENERIC, _PERSIST_LOCAL_MACHINE, _NOT_FOUND = 1, 2, 1168

    def _cred_target(addr: str) -> str:
        return f"{KEYCHAIN_SERVICE}:{addr}"

    def windows_store_password(addr: str, password: str) -> None:
        raw = password.replace(" ", "").encode("utf-16-le")
        buf = ctypes.create_string_buffer(raw, len(raw))
        cred = _CREDENTIAL()
        cred.Type = _CRED_GENERIC
        cred.TargetName = _cred_target(addr)
        cred.UserName = addr
        cred.CredentialBlobSize = len(raw)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        cred.Persist = _PERSIST_LOCAL_MACHINE
        if not _advapi.CredWriteW(ctypes.byref(cred), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def windows_read_password(addr: str) -> Optional[str]:
        ptr = _PCRED()
        if not _advapi.CredReadW(_cred_target(addr), _CRED_GENERIC, 0, ctypes.byref(ptr)):
            err = ctypes.get_last_error()
            if err == _NOT_FOUND:
                return None
            raise ctypes.WinError(err)
        try:
            c = ptr.contents
            return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        finally:
            _advapi.CredFree(ptr)

    def windows_delete_password(addr: str) -> bool:
        return bool(_advapi.CredDeleteW(_cred_target(addr), _CRED_GENERIC, 0))


def get_password() -> str:
    """App password from the system's own password store.

    macOS Keychain or Windows Credential Manager. The YAHOO_APP_PASSWORD
    environment variable wins if it is set.
    """
    pw = os.environ.get("YAHOO_APP_PASSWORD")
    if pw:
        return pw.replace(" ", "")
    addr = get_email()
    if sys.platform == "win32":
        pw = windows_read_password(addr)
        if pw:
            return pw
        raise RuntimeError(
            "No app password found in Windows Credential Manager. "
            "Run setup.ps1 again to store one.")
    try:
        out = subprocess.run(
            ["security", "find-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", addr, "-w"],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().replace(" ", "")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    raise RuntimeError(
        "No app password found. Store one with:\n"
        f"  security add-generic-password -s {KEYCHAIN_SERVICE} "
        f"-a {addr} -w '<16-char-app-password>' -U"
    )


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    mailbox      TEXT NOT NULL,
    uid          INTEGER NOT NULL,
    message_id   TEXT,
    sender_name  TEXT DEFAULT '',
    sender_email TEXT DEFAULT '',
    recipients   TEXT DEFAULT '',
    cc           TEXT DEFAULT '',
    subject      TEXT DEFAULT '',
    date_utc     TEXT,
    date_epoch   INTEGER DEFAULT 0,
    size_bytes   INTEGER DEFAULT 0,
    flags        TEXT DEFAULT '',
    synced_at    INTEGER NOT NULL,
    PRIMARY KEY (mailbox, uid)
);
CREATE INDEX IF NOT EXISTS ix_msg_sender  ON messages(sender_email);
CREATE INDEX IF NOT EXISTS ix_msg_date    ON messages(date_epoch);
CREATE INDEX IF NOT EXISTS ix_msg_size    ON messages(size_bytes);

CREATE TABLE IF NOT EXISTS mailbox_state (
    mailbox      TEXT PRIMARY KEY,
    uidvalidity  INTEGER,
    last_uid     INTEGER DEFAULT 0,
    last_sync    INTEGER DEFAULT 0,
    total        INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS candidate_sets (
    id            TEXT PRIMARY KEY,
    query_json    TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    matched_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS candidate_members (
    set_id  TEXT NOT NULL REFERENCES candidate_sets(id) ON DELETE CASCADE,
    mailbox TEXT NOT NULL,
    uid     INTEGER NOT NULL,
    PRIMARY KEY (set_id, mailbox, uid)
);

CREATE TABLE IF NOT EXISTS pending_actions (
    token       TEXT PRIMARY KEY,
    set_id      TEXT,
    action      TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER
);

CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    action       TEXT NOT NULL,
    set_id       TEXT,
    mailbox      TEXT,
    requested    INTEGER DEFAULT 0,
    succeeded    INTEGER DEFAULT 0,
    failed       INTEGER DEFAULT 0,
    details_json TEXT DEFAULT '{}',
    created_at   INTEGER NOT NULL
);
"""


def db() -> sqlite3.Connection:
    os.makedirs(APP_DIR, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def audit(conn, action, set_id=None, mailbox=None,
          requested=0, succeeded=0, failed=0, details=None) -> None:
    conn.execute(
        "INSERT INTO audit_log (action,set_id,mailbox,requested,succeeded,"
        "failed,details_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
        (action, set_id, mailbox, requested, succeeded, failed,
         json.dumps(details or {}), int(time.time())),
    )
    conn.commit()


# --------------------------------------------------------------------------
# IMAP plumbing
# --------------------------------------------------------------------------

@contextmanager
def imap(mailbox: Optional[str] = None, readonly: bool = True):
    ctx = ssl.create_default_context()
    conn = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, ssl_context=ctx)
    try:
        conn.login(get_email(), get_password())
        if mailbox:
            typ, data = conn.select(_quote_mailbox(mailbox), readonly=readonly)
            if typ != "OK":
                raise RuntimeError(
                    f"Cannot open mailbox {mailbox!r}: "
                    f"{data[0].decode(errors='replace') if data else 'unknown'}"
                )
        yield conn
    finally:
        try:
            if conn.state == "SELECTED":
                conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


def _quote_mailbox(name: str) -> str:
    return '"%s"' % name.replace('\\', '\\\\').replace('"', '\\"')


def dec(raw) -> str:
    """Decode an RFC 2047 header to a plain string."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        return str(make_header(decode_header(raw))).strip()
    except Exception:
        return str(raw).strip()


_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")
_UID_RE = re.compile(rb"UID (\d+)")
_SIZE_RE = re.compile(rb"RFC822\.SIZE (\d+)")


def list_folders() -> list[dict]:
    out = []
    with imap() as conn:
        typ, data = conn.list()
        if typ != "OK":
            return out
        for line in data:
            if not line:
                continue
            if isinstance(line, tuple):
                line = b" ".join(x for x in line if isinstance(x, bytes))
            s = line.decode("utf-8", "replace")
            m = re.match(r'\((?P<flags>[^)]*)\)\s+"(?P<delim>[^"]*)"\s+(?P<name>.+)$', s)
            if not m:
                continue
            name = m.group("name").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1]
            out.append({
                "name": name,
                "flags": m.group("flags").split(),
                "delimiter": m.group("delim"),
            })
    return out


_SPECIAL = {
    "trash": (r"\Trash", ["Trash", "Deleted", "Deleted Items"]),
    "sent": (r"\Sent", ["Sent", "Sent Items"]),
    "drafts": (r"\Drafts", ["Draft", "Drafts"]),
    "junk": (r"\Junk", ["Bulk Mail", "Spam", "Junk"]),
    "archive": (r"\Archive", ["Archive"]),
}


def resolve_special(kind: str, folders: Optional[list[dict]] = None) -> str:
    attr, fallbacks = _SPECIAL[kind]
    folders = folders if folders is not None else list_folders()
    for f in folders:
        if attr.lower() in [x.lower() for x in f["flags"]]:
            return f["name"]
    names = {f["name"].lower(): f["name"] for f in folders}
    for cand in fallbacks:
        if cand.lower() in names:
            return names[cand.lower()]
    return fallbacks[0]


def _iso_utc(epoch: int) -> Optional[str]:
    """ISO date for an epoch. Works for broken dates too: Windows cannot
    convert a time before 1970 with fromtimestamp()."""
    if not epoch:
        return None
    try:
        return (datetime(1970, 1, 1, tzinfo=timezone.utc)
                + timedelta(seconds=epoch)).isoformat()
    except OverflowError:
        return None


def parse_fetch(items) -> list[dict]:
    """Turn a raw imaplib FETCH response into header dicts."""
    rows = []
    for item in items:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        meta, blob = item[0], item[1]
        um = _UID_RE.search(meta)
        if not um:
            continue
        uid = int(um.group(1))
        fm = _FLAGS_RE.search(meta)
        flags = fm.group(1).decode("ascii", "replace").strip() if fm else ""
        sm = _SIZE_RE.search(meta)
        size = int(sm.group(1)) if sm else 0

        epoch = 0
        try:
            tt = imaplib.Internaldate2tuple(meta)
            if tt:
                epoch = int(time.mktime(tt))
        except Exception:
            pass

        msg = email.message_from_bytes(blob if isinstance(blob, bytes) else b"")
        subject = dec(msg.get("Subject"))
        from_raw = dec(msg.get("From"))
        name, addr = email.utils.parseaddr(from_raw)

        hdr_date = msg.get("Date")
        if hdr_date:
            try:
                dt = email.utils.parsedate_to_datetime(hdr_date)
                if dt is not None:
                    epoch = int(dt.timestamp())
            except Exception:
                pass

        rows.append({
            "uid": uid,
            "flags": flags,
            "size_bytes": size,
            "message_id": (msg.get("Message-ID") or "").strip(),
            "subject": subject,
            "sender_name": name or "",
            "sender_email": (addr or "").lower(),
            "recipients": dec(msg.get("To"))[:500],
            "cc": dec(msg.get("Cc"))[:500],
            "date_epoch": epoch,
            "date_utc": _iso_utc(epoch),
        })
    return rows


def chunked(seq: list, n: int) -> Iterable[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def uidset(uids: list[int]) -> str:
    return ",".join(str(u) for u in uids)


# --------------------------------------------------------------------------
# Tools: status / folders / sync
# --------------------------------------------------------------------------

@mcp.tool()
def mail_status() -> str:
    """Check the Yahoo connection and report local index freshness.

    Run this first if anything seems wrong. Verifies credentials, lists
    mailboxes, and shows how current the local message index is.
    """
    lines = [f"Account: {get_email()}"]
    try:
        folders = list_folders()
        lines.append(f"IMAP: connected to {IMAP_HOST} ({len(folders)} folders)")
        lines.append("Folders: " + ", ".join(f["name"] for f in folders))
        lines.append(f"Trash resolves to: {resolve_special('trash', folders)!r}")
    except Exception as exc:
        lines.append(f"IMAP: FAILED - {exc}")
        return "\n".join(lines)

    conn = db()
    lines.append(f"\nLocal index: {DB_PATH}")
    rows = conn.execute(
        "SELECT mailbox, total, last_uid, last_sync FROM mailbox_state"
    ).fetchall()
    if not rows:
        lines.append("  (empty - run mail_sync first)")
    for r in rows:
        n = conn.execute("SELECT COUNT(*) FROM messages WHERE mailbox=?",
                         (r["mailbox"],)).fetchone()[0]
        age = int(time.time()) - (r["last_sync"] or 0)
        lines.append(f"  {r['mailbox']}: {n} indexed / {r['total']} on server, "
                     f"last sync {age // 60} min ago")
    conn.close()
    return "\n".join(lines)


@mcp.tool()
def mail_folders() -> str:
    """List all Yahoo mail folders with their special-use roles."""
    folders = list_folders()
    out = []
    for f in folders:
        role = [k for k, (attr, _) in _SPECIAL.items()
                if attr.lower() in [x.lower() for x in f["flags"]]]
        out.append(f"  {f['name']}" + (f"  [{role[0]}]" if role else ""))
    return "Folders:\n" + "\n".join(out)


def search_windowed(im, window_days: int = 30, max_window_days: int = 365,
                    cap: int = 200000, max_steps: int = 2000) -> list[int]:
    """Enumerate UIDs by walking backwards in date windows.

    Yahoo caps what a single `UID SEARCH ALL` will return (10,000 in
    practice), which silently hides older mail. Windowed SINCE/BEFORE
    searches each return a small result set, so nothing is truncated.

    Termination is exact, not a heuristic: an empty window triggers a
    `BEFORE <start>` probe, and the walk stops only when the server
    confirms no mail at all predates that point. A dormant stretch in the
    middle of a mailbox therefore cannot cut the walk short - the window
    just widens to cross it quickly.
    """
    def fmt(d) -> str:
        return d.strftime("%d-%b-%Y")

    uids: set[int] = set()
    end = datetime.now(timezone.utc).date() + timedelta(days=1)
    win, steps = window_days, 0

    while len(uids) < cap and steps < max_steps:
        steps += 1
        start = end - timedelta(days=win)
        typ, data = im.uid("SEARCH", None, "SINCE", fmt(start), "BEFORE", fmt(end))
        got = [int(x) for x in (data[0] or b"").split()] if typ == "OK" else []
        if got:
            uids.update(got)
            win = window_days              # dense region - back to fine steps
        else:
            typ2, data2 = im.uid("SEARCH", None, "BEFORE", fmt(start))
            older = (data2[0] or b"").split() if typ2 == "OK" else []
            if not older:
                break                      # server confirms nothing older
            win = min(win * 2, max_window_days)   # sparse - stride further
        end = start
    return sorted(uids)


def reconcile_deletions(conn, im, mailbox: str) -> tuple[int, bool]:
    """Drop local rows for messages that no longer exist on the server.

    Asks the server which of our known UIDs still resolve. A batch whose
    SEARCH fails aborts the whole reconcile rather than risking a false
    wipe - returns (0, False) so the caller can report it honestly.
    """
    local = [r[0] for r in conn.execute(
        "SELECT uid FROM messages WHERE mailbox=? ORDER BY uid", (mailbox,))]
    if not local:
        return 0, True
    alive: set[int] = set()
    for batch in chunked(local, 1000):
        typ, data = im.uid("SEARCH", None, "UID", uidset(batch))
        if typ != "OK":
            return 0, False
        alive.update(int(x) for x in (data[0] or b"").split())
    gone = [u for u in local if u not in alive]
    for batch in chunked(gone, 500):
        conn.execute("DELETE FROM messages WHERE mailbox=? AND uid IN (%s)"
                     % ",".join("?" * len(batch)), [mailbox] + batch)
    conn.commit()
    return len(gone), True


def refresh_flags(conn, im, mailbox: str) -> None:
    """Update read/unread and star on messages we already know. They can change
    on a phone or on the website after the first sync."""
    for key, flag in (("SEEN", "\\Seen"), ("FLAGGED", "\\Flagged")):
        typ, data = im.uid("SEARCH", None, key)
        if typ != "OK":
            continue
        on = {int(x) for x in (data[0] or b"").split()}
        todo = []
        for uid, flags in conn.execute(
                "SELECT uid, flags FROM messages WHERE mailbox=?", (mailbox,)):
            have = (flags or "").split()
            if (uid in on) != (flag in have):
                new = have + [flag] if uid in on else [f for f in have if f != flag]
                todo.append((" ".join(new), mailbox, uid))
        conn.executemany("UPDATE messages SET flags=? WHERE mailbox=? AND uid=?", todo)
    conn.commit()


@mcp.tool()
def mail_sync(mailbox: str = "INBOX", full: bool = False, deep: bool = False,
              reconcile: bool = True, max_messages: int = 20000) -> str:
    """Pull message headers from Yahoo into the local index.

    Fast, incremental, and header-only - it never downloads message bodies.
    Searching runs against this index, so sync before searching.

    Args:
        mailbox: Folder to index. Default INBOX.
        full: Discard the local copy of this folder and re-index it.
        deep: Enumerate by date windows instead of one SEARCH ALL. Slower.
            Use when the index holds fewer messages than the server reports.
            It cannot get past Yahoo's limit of the newest 10,000 messages
            per folder.
        reconcile: Also drop local rows for messages deleted on the server,
            so the index reflects removals as well as additions.
        max_messages: Cap on messages pulled in one run (newest first).
    """
    conn = db()
    started = time.time()
    removed, reconciled_ok = 0, True
    with imap(mailbox, readonly=True) as im:
        typ, data = im.status(_quote_mailbox(mailbox), "(UIDVALIDITY MESSAGES)")
        uidvalidity, total = 0, 0
        if typ == "OK" and data:
            s = data[0].decode("utf-8", "replace")
            mv = re.search(r"UIDVALIDITY (\d+)", s)
            mt = re.search(r"MESSAGES (\d+)", s)
            uidvalidity = int(mv.group(1)) if mv else 0
            total = int(mt.group(1)) if mt else 0

        prev = conn.execute("SELECT * FROM mailbox_state WHERE mailbox=?",
                            (mailbox,)).fetchone()
        if prev and prev["uidvalidity"] and prev["uidvalidity"] != uidvalidity:
            conn.execute("DELETE FROM messages WHERE mailbox=?", (mailbox,))
            conn.commit()
            prev = None
            full = True

        if full:
            conn.execute("DELETE FROM messages WHERE mailbox=?", (mailbox,))
            conn.commit()
            prev = None

        last_uid = 0 if (full or not prev) else (prev["last_uid"] or 0)

        if deep:
            uids = search_windowed(im)
        else:
            criterion = "ALL" if last_uid == 0 else f"UID {last_uid + 1}:*"
            typ, data = im.uid("SEARCH", None, criterion)
            if typ != "OK":
                conn.close()
                return f"SEARCH failed on {mailbox}"
            uids = [int(x) for x in (data[0] or b"").split()]

        # A deep run is looking for older mail, so it must keep lower UIDs too.
        if last_uid and not deep:
            uids = [u for u in uids if u > last_uid]
        known = {r[0] for r in conn.execute(
            "SELECT uid FROM messages WHERE mailbox=?", (mailbox,))}
        uids = sorted(u for u in uids if u not in known)
        if len(uids) > max_messages:
            uids = uids[-max_messages:]

        if reconcile and not full:
            removed, reconciled_ok = reconcile_deletions(conn, im, mailbox)
        if not full:
            refresh_flags(conn, im, mailbox)

        if not uids:
            conn.execute(
                "INSERT INTO mailbox_state (mailbox,uidvalidity,last_uid,last_sync,total)"
                " VALUES (?,?,?,?,?) ON CONFLICT(mailbox) DO UPDATE SET"
                " last_sync=excluded.last_sync, total=excluded.total,"
                " uidvalidity=excluded.uidvalidity",
                (mailbox, uidvalidity, last_uid, int(time.time()), total))
            conn.commit()
            note = _sync_note(removed, reconciled_ok, total, deep)
            conn.close()
            return (f"{mailbox}: no new messages "
                    f"({total} on server).{note}")

        parts = ("(UID FLAGS RFC822.SIZE INTERNALDATE "
                 "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)])")
        stored, maxuid = 0, last_uid
        now = int(time.time())
        for batch in chunked(uids, FETCH_BATCH):
            typ, items = im.uid("FETCH", uidset(batch), parts)
            if typ != "OK":
                continue
            rows = parse_fetch(items)
            conn.executemany(
                "INSERT INTO messages (mailbox,uid,message_id,sender_name,"
                "sender_email,recipients,cc,subject,date_utc,date_epoch,"
                "size_bytes,flags,synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(mailbox,uid) DO UPDATE SET flags=excluded.flags,"
                " synced_at=excluded.synced_at",
                [(mailbox, r["uid"], r["message_id"], r["sender_name"],
                  r["sender_email"], r["recipients"], r["cc"], r["subject"],
                  r["date_utc"], r["date_epoch"], r["size_bytes"], r["flags"], now)
                 for r in rows])
            conn.commit()
            stored += len(rows)
            if rows:
                maxuid = max(maxuid, max(r["uid"] for r in rows))

        conn.execute(
            "INSERT INTO mailbox_state (mailbox,uidvalidity,last_uid,last_sync,total)"
            " VALUES (?,?,?,?,?) ON CONFLICT(mailbox) DO UPDATE SET"
            " uidvalidity=excluded.uidvalidity, last_uid=excluded.last_uid,"
            " last_sync=excluded.last_sync, total=excluded.total",
            (mailbox, uidvalidity, maxuid, int(time.time()), total))
        conn.commit()

    indexed = conn.execute("SELECT COUNT(*) FROM messages WHERE mailbox=?",
                           (mailbox,)).fetchone()[0]
    note = _sync_note(removed, reconciled_ok, total, deep)
    conn.close()
    return (f"{mailbox}: indexed {stored} new message(s) in "
            f"{time.time() - started:.1f}s. "
            f"Local index now holds {indexed} of {total} server messages.{note}")


def _sync_note(removed: int, reconciled_ok: bool, total: int, deep: bool) -> str:
    bits = []
    if removed:
        bits.append(f"Dropped {removed} message(s) deleted on the server.")
    if not reconciled_ok:
        bits.append("Deletion reconcile was skipped - a server SEARCH failed, "
                    "so no rows were removed (index may list stale messages).")
    if total >= 10000:
        bits.append("Yahoo gives apps only the newest 10,000 messages per folder. "
                    "This folder is at that limit, so older mail may exist that "
                    "cannot be reached here. Use Yahoo's website for it.")
    return ("\n" + "\n".join(bits)) if bits else ""


# --------------------------------------------------------------------------
# Tools: search
# --------------------------------------------------------------------------

def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


@mcp.tool()
def mail_search(sender: str = "", subject: str = "", body: str = "",
                unread: Optional[bool] = None, flagged: Optional[bool] = None,
                after: str = "", before: str = "",
                older_than_days: int = 0,
                min_size_mb: float = 0.0, max_size_mb: float = 0.0,
                mailbox: str = "INBOX", limit: int = 25) -> str:
    """Search indexed mail and build a reusable candidate set.

    Returns a preview plus a candidate_set_id. Pass that id to mail_mark,
    mail_move, or mail_delete to act on the whole match without re-listing
    every message. This is the normal entry point for requests like
    "delete all LinkedIn email older than a year".

    Args:
        sender: Substring matched against sender name and address.
        subject: Substring matched against the subject line.
        body: Full-text search of message bodies (server-side, slower).
        unread: True for unread only, False for read only.
        flagged: True for starred only, False for unstarred only.
        after: ISO date, e.g. 2026-01-01 - messages on or after this date.
        before: ISO date - messages strictly before this date.
        older_than_days: Convenience filter, e.g. 365 for "older than a year".
        min_size_mb: Only messages at least this large.
        max_size_mb: Only messages at most this large.
        mailbox: Folder to search. Default INBOX.
        limit: How many messages to show in the preview. The candidate set
            still contains every match.
    """
    conn = db()
    where, args = ["mailbox = ?"], [mailbox]

    if sender:
        where.append("(LOWER(sender_email) LIKE ? OR LOWER(sender_name) LIKE ?)")
        args += [f"%{sender.lower()}%"] * 2
    if subject:
        where.append("LOWER(subject) LIKE ?")
        args.append(f"%{subject.lower()}%")
    if unread is True:
        where.append("flags NOT LIKE '%\\Seen%'")
    elif unread is False:
        where.append("flags LIKE '%\\Seen%'")
    if flagged is True:
        where.append("flags LIKE '%\\Flagged%'")
    elif flagged is False:
        where.append("flags NOT LIKE '%\\Flagged%'")

    def _epoch(s: str) -> int:
        return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())

    if after:
        where.append("date_epoch >= ?")
        args.append(_epoch(after))
    if before:
        where.append("date_epoch < ?")
        args.append(_epoch(before))
    if older_than_days:
        cutoff = int((datetime.now(timezone.utc)
                      - timedelta(days=older_than_days)).timestamp())
        where.append("date_epoch < ? AND date_epoch > 0")
        args.append(cutoff)
    if min_size_mb:
        where.append("size_bytes >= ?")
        args.append(int(min_size_mb * 1024 * 1024))
    if max_size_mb:
        where.append("size_bytes <= ?")
        args.append(int(max_size_mb * 1024 * 1024))

    sql = ("SELECT uid, sender_name, sender_email, subject, date_utc, "
           "date_epoch, size_bytes, flags FROM messages WHERE "
           + " AND ".join(where) + " ORDER BY date_epoch DESC")
    rows = conn.execute(sql, args).fetchall()

    if body:
        with imap(mailbox, readonly=True) as im:
            typ, data = im.uid("SEARCH", None, "BODY", f'"{body}"')
            hits = set(int(x) for x in (data[0] or b"").split()) if typ == "OK" else set()
        rows = [r for r in rows if r["uid"] in hits]

    if not rows:
        conn.close()
        return ("No messages matched. If the index is stale, run mail_sync "
                f"on {mailbox} first.")

    set_id = "cs_" + secrets.token_hex(6)
    query = {"sender": sender, "subject": subject, "body": body,
             "unread": unread, "flagged": flagged, "after": after,
             "before": before, "older_than_days": older_than_days,
             "min_size_mb": min_size_mb, "max_size_mb": max_size_mb,
             "mailbox": mailbox}
    conn.execute("INSERT INTO candidate_sets (id,query_json,created_at,matched_count)"
                 " VALUES (?,?,?,?)",
                 (set_id, json.dumps(query), int(time.time()), len(rows)))
    conn.executemany("INSERT INTO candidate_members (set_id,mailbox,uid) VALUES (?,?,?)",
                     [(set_id, mailbox, r["uid"]) for r in rows])
    conn.commit()

    total_bytes = sum(r["size_bytes"] for r in rows)
    unread_n = sum(1 for r in rows if "\\Seen" not in (r["flags"] or ""))
    senders: dict[str, int] = {}
    for r in rows:
        key = r["sender_email"] or r["sender_name"] or "(unknown)"
        senders[key] = senders.get(key, 0) + 1
    top = sorted(senders.items(), key=lambda kv: -kv[1])[:5]

    out = [
        f"{len(rows)} message(s) matched in {mailbox}.",
        f"candidate_set_id: {set_id}",
        f"Total size: {_fmt_size(total_bytes)}   Unread: {unread_n}",
        f"Date range: {rows[-1]['date_utc']}  ->  {rows[0]['date_utc']}",
        "Top senders: " + ", ".join(f"{s} ({n})" for s, n in top),
        "",
        f"Showing newest {min(limit, len(rows))}:",
    ]
    for r in rows[:limit]:
        star = "*" if "\\Flagged" in (r["flags"] or "") else " "
        seen = " " if "\\Seen" in (r["flags"] or "") else "U"
        date = (r["date_utc"] or "")[:10]
        who = (r["sender_email"] or r["sender_name"])[:34]
        subj = (r["subject"] or "(no subject)")[:60]
        out.append(f" {seen}{star} uid={r['uid']:<8} {date}  "
                   f"{who:<34}  {subj}  [{_fmt_size(r['size_bytes'])}]")

    out.append("")
    out.append(f"Act on all {len(rows)} with candidate_set_id={set_id} "
               "via mail_mark / mail_move / mail_delete.")
    conn.close()
    return "\n".join(out)


@mcp.tool()
def mail_read(uid: int, mailbox: str = "INBOX", max_chars: int = 6000) -> str:
    """Read one message in full: headers, body text, and attachment list.

    Args:
        uid: Message UID, as shown by mail_search.
        mailbox: Folder the message lives in.
        max_chars: Truncate the body beyond this many characters.
    """
    with imap(mailbox, readonly=True) as im:
        typ, items = im.uid("FETCH", str(uid), "(RFC822)")
        if typ != "OK" or not items or not isinstance(items[0], tuple):
            return f"Message uid={uid} not found in {mailbox}."
        msg = email.message_from_bytes(items[0][1])

    text, attachments = "", []
    for part in msg.walk():
        ctype = part.get_content_type()
        disp = str(part.get("Content-Disposition") or "")
        if "attachment" in disp or (part.get_filename() and ctype != "text/plain"):
            attachments.append(
                f"{dec(part.get_filename()) or '(unnamed)'} "
                f"[{ctype}, {_fmt_size(len(part.get_payload(decode=True) or b''))}]")
            continue
        if ctype == "text/plain" and not text:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
    if not text:
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                payload = part.get_payload(decode=True) or b""
                html = payload.decode(part.get_content_charset() or "utf-8", "replace")
                text = re.sub(r"<[^>]+>", " ", html)
                text = re.sub(r"[ \t]+", " ", text)
                text = re.sub(r"\n\s*\n+", "\n\n", text)
                break

    head = [
        f"From:    {dec(msg.get('From'))}",
        f"To:      {dec(msg.get('To'))}",
        f"Cc:      {dec(msg.get('Cc'))}" if msg.get("Cc") else None,
        f"Date:    {msg.get('Date')}",
        f"Subject: {dec(msg.get('Subject'))}",
        f"UID:     {uid}  (mailbox {mailbox})",
    ]
    out = [x for x in head if x]
    if attachments:
        out.append("Attachments: " + "; ".join(attachments))
    out.append("-" * 60)
    body = text.strip()
    out.append(body[:max_chars] + ("\n\n[...truncated...]" if len(body) > max_chars else ""))
    return "\n".join(out)


# --------------------------------------------------------------------------
# Resolving a target message set
# --------------------------------------------------------------------------

def resolve_targets(conn, candidate_set_id: str, mailbox: str,
                    uids: Optional[list[int]]) -> tuple[str, list[int], Optional[str]]:
    if candidate_set_id:
        rows = conn.execute(
            "SELECT mailbox, uid FROM candidate_members WHERE set_id=? ORDER BY uid",
            (candidate_set_id,)).fetchall()
        if not rows:
            raise RuntimeError(f"Unknown or empty candidate_set_id {candidate_set_id!r}. "
                               "Run mail_search again.")
        boxes = {r["mailbox"] for r in rows}
        if len(boxes) > 1:
            raise RuntimeError("Candidate set spans multiple mailboxes; "
                               "re-run mail_search scoped to one.")
        return boxes.pop(), [r["uid"] for r in rows], candidate_set_id
    if uids:
        return mailbox, list(uids), None
    raise RuntimeError("Provide either candidate_set_id or an explicit uids list.")


def issue_token(conn, action: str, set_id: Optional[str], params: dict) -> str:
    token = "tok_" + secrets.token_hex(8)
    now = int(time.time())
    conn.execute(
        "INSERT INTO pending_actions (token,set_id,action,params_json,"
        "created_at,expires_at) VALUES (?,?,?,?,?,?)",
        (token, set_id, action, json.dumps(params), now, now + TOKEN_TTL_SECONDS))
    conn.commit()
    return token


def redeem_token(conn, token: str, action: str) -> dict:
    row = conn.execute("SELECT * FROM pending_actions WHERE token=?",
                       (token,)).fetchone()
    if not row:
        raise RuntimeError("Unknown confirm_token. Re-run the call without a "
                           "token to get a fresh preview.")
    if row["used_at"]:
        raise RuntimeError("This confirm_token was already used.")
    if row["action"] != action:
        raise RuntimeError(f"Token was issued for {row['action']}, not {action}.")
    if time.time() > row["expires_at"]:
        raise RuntimeError("confirm_token expired (10 min limit). Re-run for a new one.")
    conn.execute("UPDATE pending_actions SET used_at=? WHERE token=?",
                 (int(time.time()), token))
    conn.commit()
    return json.loads(row["params_json"])


def preview_lines(conn, mailbox: str, uids: list[int], n: int = 10) -> list[str]:
    if not uids:
        return []
    qs = ",".join("?" * min(len(uids), 500))
    rows = conn.execute(
        f"SELECT uid,sender_email,subject,date_utc,size_bytes FROM messages "
        f"WHERE mailbox=? AND uid IN ({qs}) ORDER BY date_epoch DESC LIMIT ?",
        [mailbox] + uids[:500] + [n]).fetchall()
    return [f"  {(r['date_utc'] or '')[:10]}  {(r['sender_email'] or '')[:32]:<32}  "
            f"{(r['subject'] or '(no subject)')[:52]}" for r in rows]


# --------------------------------------------------------------------------
# Tools: mark / move / delete
# --------------------------------------------------------------------------

@mcp.tool()
def mail_mark(action: str, candidate_set_id: str = "",
              mailbox: str = "INBOX", uids: Optional[list[int]] = None) -> str:
    """Mark messages read, unread, starred, or unstarred. Fully reversible.

    Args:
        action: One of read, unread, star, unstar.
        candidate_set_id: Act on a whole set from mail_search.
        mailbox: Folder, when passing explicit uids.
        uids: Explicit message UIDs instead of a candidate set.
    """
    flag_map = {"read": ("+FLAGS", r"\Seen"), "unread": ("-FLAGS", r"\Seen"),
                "star": ("+FLAGS", r"\Flagged"), "unstar": ("-FLAGS", r"\Flagged")}
    if action not in flag_map:
        return f"action must be one of {', '.join(flag_map)}"
    conn = db()
    box, targets, set_id = resolve_targets(conn, candidate_set_id, mailbox, uids)
    if len(targets) > MAX_UIDS_PER_ACTION:
        conn.close()
        return f"Refusing to touch {len(targets)} messages at once (cap {MAX_UIDS_PER_ACTION})."
    op, flag = flag_map[action]
    ok = 0
    with imap(box, readonly=False) as im:
        for batch in chunked(targets, FETCH_BATCH):
            typ, _ = im.uid("STORE", uidset(batch), op, f"({flag})")
            if typ == "OK":
                ok += len(batch)
    conn.execute("UPDATE messages SET synced_at=0 WHERE mailbox=?", (box,))
    audit(conn, f"mark:{action}", set_id, box, len(targets), ok, len(targets) - ok)
    conn.close()
    return (f"Marked {ok}/{len(targets)} message(s) as {action} in {box}. "
            "Run mail_sync to refresh cached flags.")


@mcp.tool()
def mail_move(destination: str, candidate_set_id: str = "",
              mailbox: str = "INBOX", uids: Optional[list[int]] = None) -> str:
    """Move messages to another folder, e.g. Archive. Reversible.

    Args:
        destination: Target folder name, or one of archive, junk, trash.
        candidate_set_id: Act on a whole set from mail_search.
        mailbox: Source folder, when passing explicit uids.
        uids: Explicit message UIDs instead of a candidate set.
    """
    conn = db()
    box, targets, set_id = resolve_targets(conn, candidate_set_id, mailbox, uids)
    if len(targets) > MAX_UIDS_PER_ACTION:
        conn.close()
        return f"Refusing to move {len(targets)} messages at once (cap {MAX_UIDS_PER_ACTION})."
    dest = (resolve_special(destination.lower())
            if destination.lower() in _SPECIAL else destination)
    ok = _move(box, targets, dest)
    conn.execute("DELETE FROM messages WHERE mailbox=? AND uid IN (%s)"
                 % ",".join("?" * len(targets)), [box] + targets)
    audit(conn, "move", set_id, box, len(targets), ok, len(targets) - ok,
          {"destination": dest})
    conn.close()
    return f"Moved {ok}/{len(targets)} message(s) from {box} to {dest}."


def _move(box: str, targets: list[int], dest: str) -> int:
    ok = 0
    with imap(box, readonly=False) as im:
        for batch in chunked(targets, FETCH_BATCH):
            s = uidset(batch)
            typ, _ = im.uid("MOVE", s, _quote_mailbox(dest))
            if typ != "OK":  # server without RFC 6851 MOVE
                typ, _ = im.uid("COPY", s, _quote_mailbox(dest))
                if typ == "OK":
                    im.uid("STORE", s, "+FLAGS", r"(\Deleted)")
                    im.expunge()
            if typ == "OK":
                ok += len(batch)
    return ok


@mcp.tool()
def mail_delete(candidate_set_id: str = "", mailbox: str = "INBOX",
                uids: Optional[list[int]] = None, permanent: bool = False,
                confirm_token: str = "") -> str:
    """Delete messages. TWO-PHASE: first call previews, second call executes.

    Call once without confirm_token to see exactly what would go and get a
    token. Call again with that token to carry it out. By default messages
    move to Trash and stay recoverable; permanent=True expunges them for good.

    Args:
        candidate_set_id: Set from mail_search - the usual way to bulk delete.
        mailbox: Folder, when passing explicit uids.
        uids: Explicit message UIDs instead of a candidate set.
        permanent: True to expunge instead of moving to Trash. Irreversible.
        confirm_token: The token from the preview call.
    """
    conn = db()
    try:
        if confirm_token:
            params = redeem_token(conn, confirm_token, "delete")
            box = params["mailbox"]
            targets = params["uids"]
            set_id = params.get("set_id")
            permanent = params["permanent"]
            if permanent:
                ok = 0
                with imap(box, readonly=False) as im:
                    for batch in chunked(targets, FETCH_BATCH):
                        typ, _ = im.uid("STORE", uidset(batch), "+FLAGS", r"(\Deleted)")
                        if typ == "OK":
                            ok += len(batch)
                    im.expunge()
                verb = "permanently deleted"
            else:
                trash = resolve_special("trash")
                ok = _move(box, targets, trash)
                verb = f"moved to {trash}"
            if targets:
                conn.execute("DELETE FROM messages WHERE mailbox=? AND uid IN (%s)"
                             % ",".join("?" * len(targets)), [box] + targets)
            audit(conn, "delete:permanent" if permanent else "delete:trash",
                  set_id, box, len(targets), ok, len(targets) - ok)
            return f"{ok}/{len(targets)} message(s) {verb} from {box}."

        box, targets, set_id = resolve_targets(conn, candidate_set_id, mailbox, uids)
        if len(targets) > MAX_UIDS_PER_ACTION:
            return (f"Refusing to delete {len(targets)} messages at once "
                    f"(cap {MAX_UIDS_PER_ACTION}). Narrow the search.")
        qs = ",".join("?" * min(len(targets), 500))
        agg = conn.execute(
            f"SELECT COUNT(*) c, COALESCE(SUM(size_bytes),0) b FROM messages "
            f"WHERE mailbox=? AND uid IN ({qs})", [box] + targets[:500]).fetchone()
        token = issue_token(conn, "delete", set_id,
                            {"mailbox": box, "uids": targets,
                             "permanent": permanent, "set_id": set_id})
        mode = ("PERMANENT DELETE - NOT RECOVERABLE" if permanent
                else f"move to {resolve_special('trash')} - recoverable")
        lines = [
            f"PREVIEW - nothing has been deleted yet.",
            f"Target: {len(targets)} message(s) in {box}",
            f"Mode:   {mode}",
            f"Size:   ~{_fmt_size(agg['b'])} across the first {agg['c']} sampled",
            "",
            "Sample of what would go:",
            *preview_lines(conn, box, targets, 10),
            "",
            f"To proceed, call mail_delete again with confirm_token='{token}' "
            f"(expires in {TOKEN_TTL_SECONDS // 60} minutes).",
        ]
        return "\n".join(lines)
    except Exception as exc:
        return f"Error: {exc}"
    finally:
        conn.commit()
        conn.close()


# --------------------------------------------------------------------------
# Tools: send
# --------------------------------------------------------------------------

@mcp.tool()
def mail_send(to: str, subject: str = "", body: str = "", cc: str = "",
              reply_to_uid: int = 0, reply_to_mailbox: str = "INBOX",
              draft_only: bool = False, confirm_token: str = "") -> str:
    """Send an email or reply. TWO-PHASE: first call previews, second sends.

    Call once without confirm_token to review the exact outgoing message and
    get a token, then call again with the token to send.

    Args:
        to: Recipient address(es), comma separated.
        subject: Subject line. Auto-filled with Re: ... when replying.
        body: Plain-text message body.
        cc: Cc address(es), comma separated.
        reply_to_uid: UID of a message to reply to - sets threading headers
            and quotes the original.
        reply_to_mailbox: Folder holding that message.
        draft_only: Save to the Drafts folder instead of sending.
        confirm_token: The token from the preview call.
    """
    conn = db()
    try:
        if confirm_token:
            p = redeem_token(conn, confirm_token, "send")
            msg = EmailMessage()
            msg["From"] = get_email()
            msg["To"] = p["to"]
            if p["cc"]:
                msg["Cc"] = p["cc"]
            msg["Subject"] = p["subject"]
            msg["Date"] = email.utils.formatdate(localtime=True)
            msg["Message-ID"] = email.utils.make_msgid()
            if p.get("in_reply_to"):
                msg["In-Reply-To"] = p["in_reply_to"]
                msg["References"] = p["in_reply_to"]
            msg.set_content(p["body"])

            if p["draft_only"]:
                drafts = resolve_special("drafts")
                with imap() as im:
                    im.append(_quote_mailbox(drafts), r"(\Draft)",
                              imaplib.Time2Internaldate(time.time()),
                              msg.as_bytes())
                audit(conn, "draft", None, drafts, 1, 1, 0, {"to": p["to"]})
                return f"Draft saved to {drafts}: \"{p['subject']}\" -> {p['to']}"

            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=45) as s:
                s.login(get_email(), get_password())
                s.send_message(msg)
            try:
                sent = resolve_special("sent")
                with imap() as im:
                    im.append(_quote_mailbox(sent), r"(\Seen)",
                              imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            except Exception:
                pass
            audit(conn, "send", None, None, 1, 1, 0,
                  {"to": p["to"], "subject": p["subject"]})
            return f"Sent to {p['to']}: \"{p['subject']}\""

        in_reply_to, quoted = "", ""
        if reply_to_uid:
            with imap(reply_to_mailbox, readonly=True) as im:
                typ, items = im.uid("FETCH", str(reply_to_uid), "(RFC822)")
                if typ == "OK" and items and isinstance(items[0], tuple):
                    orig = email.message_from_bytes(items[0][1])
                    in_reply_to = (orig.get("Message-ID") or "").strip()
                    if not to:
                        to = email.utils.parseaddr(dec(orig.get("From")))[1]
                    if not subject:
                        osub = dec(orig.get("Subject"))
                        subject = osub if osub.lower().startswith("re:") else f"Re: {osub}"
                    quoted = (f"\n\nOn {orig.get('Date')}, "
                              f"{dec(orig.get('From'))} wrote:\n> ...")
        if not to:
            return "Error: no recipient. Provide `to` or a valid reply_to_uid."

        full_body = body + quoted
        token = issue_token(conn, "send", None,
                            {"to": to, "cc": cc, "subject": subject,
                             "body": full_body, "draft_only": draft_only,
                             "in_reply_to": in_reply_to})
        action = "SAVE AS DRAFT" if draft_only else "SEND"
        return "\n".join([
            f"PREVIEW - nothing has been {'saved' if draft_only else 'sent'} yet.",
            f"Action:  {action}",
            f"From:    {get_email()}",
            f"To:      {to}" + (f"\nCc:      {cc}" if cc else ""),
            f"Subject: {subject}",
            (f"Threading: reply to {in_reply_to}" if in_reply_to else ""),
            "-" * 60,
            full_body[:2000],
            "-" * 60,
            f"To proceed, call mail_send again with confirm_token='{token}' "
            f"(expires in {TOKEN_TTL_SECONDS // 60} minutes).",
        ])
    except Exception as exc:
        return f"Error: {exc}"
    finally:
        conn.commit()
        conn.close()


@mcp.tool()
def mail_audit(limit: int = 20) -> str:
    """Show a log of every change this server has made to the mailbox."""
    conn = db()
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    if not rows:
        return "No mailbox changes recorded yet."
    out = ["When (UTC)           Action            Box      Req  OK  Fail  Details"]
    for r in rows:
        when = datetime.fromtimestamp(r["created_at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        out.append(f"{when}  {r['action']:<17} {(r['mailbox'] or '-'):<8} "
                   f"{r['requested']:>4} {r['succeeded']:>3} {r['failed']:>4}  "
                   f"{r['details_json'][:60]}")
    return "\n".join(out)


if __name__ == "__main__":
    mcp.run()
