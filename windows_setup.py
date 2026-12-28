#!/usr/bin/env python3
"""Windows helper used by setup.ps1. You don't need to run it yourself.

  python windows_setup.py save EMAIL     ask for the app password and store it
  python windows_setup.py has EMAIL      exit code 0 if a password is stored
  python windows_setup.py test           connect to Yahoo and list folders
  python windows_setup.py register       add the server to Claude Desktop
  python windows_setup.py uninstall      remove the password and the server entry
"""
import getpass
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "yahoo-mail"
FILE = "claude_desktop_config.json"


def config_dirs() -> list[Path]:
    """Every folder Claude Desktop may read its settings from.

    The current installer is an MSIX package. Windows gives it a private copy
    of AppData, so it reads a different file from the one that its own
    "Edit Config" button opens. We write to each folder that is in use.
    """
    out = []
    packages = Path(os.environ["LOCALAPPDATA"]) / "Packages"
    if packages.is_dir():
        for p in sorted(packages.glob("Claude_*")):
            out.append(p / "LocalCache" / "Roaming" / "Claude")
    classic = Path(os.environ["APPDATA"]) / "Claude"
    if classic.is_dir() or not out:
        out.append(classic)
    return out


def load(path: Path) -> dict:
    if not path.exists() or not path.read_text(encoding="utf-8-sig").strip():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("the file is not a JSON object")
    return data


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def register() -> int:
    entry = {"command": str(HERE / "venv" / "Scripts" / "python.exe"),
             "args": [str(HERE / "server.py")]}
    todo = []
    for d in config_dirs():                 # read all first, so a bad file changes nothing
        path = d / FILE
        try:
            data = load(path)
        except (ValueError, OSError) as e:
            print(f"    STOP: could not read {path}\n    {e}\n    Nothing was changed. Fix that file, then run setup.ps1 again.")
            return 1
        servers = data.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            print(f'    STOP: "mcpServers" in {path} is not valid. Nothing was changed.')
            return 1
        servers[NAME] = entry
        todo.append((path, data))
    for path, data in todo:
        write(path, data)
        others = [k for k in data["mcpServers"] if k != NAME]
        print(f"    added '{NAME}' to {path}")
        print(f"    other servers kept: {', '.join(others) or 'none'}")
    return 0


def uninstall() -> int:
    import server
    try:
        addr = server.get_email()
        gone = server.windows_delete_password(addr)
        print("    app password removed" if gone else "    no app password was stored")
    except RuntimeError:
        print("    no Yahoo address configured")
    for d in config_dirs():
        path = d / FILE
        try:
            data = load(path)
        except (ValueError, OSError) as e:
            print(f"    could not read {path}: {e}")
            continue
        if isinstance(data.get("mcpServers"), dict) and data["mcpServers"].pop(NAME, None):
            write(path, data)
            print(f"    removed '{NAME}' from {path}")
    print("    Now delete the app password in your Yahoo account too. That is what ends access.")
    return 0


def save(addr: str) -> int:
    import server
    pw = "".join(os.environ.get("YAHOO_APP_PASSWORD", "").split())
    for _ in range(5):
        if pw:
            break
        pw = "".join(getpass.getpass("    Type or paste the app password (nothing shows), then press Enter: ").split())
        if not pw:
            print("    Nothing was entered. Try again.")
    if not pw:
        print("    No password given.")
        return 1
    server.windows_store_password(addr, pw)
    (HERE / "config.json").write_text(json.dumps({"email": addr}, indent=2), encoding="utf-8")
    print("    stored in Windows Credential Manager")
    return 0


def test() -> int:
    import server
    out = server.mail_status()
    # Folder names can be private (banks, employers), so show only the result line.
    print("\n".join("    " + ln for ln in out.splitlines() if ln.startswith("IMAP:")))
    if "FAILED" in out:
        print("\n    Login failed? Check that you pasted an APP password, not your normal one.")
        return 1
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):         # folder names can hold any character
        stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.platform != "win32":
        print("This helper is for Windows. On a Mac, run setup.sh.")
        return 1
    a = sys.argv[1:]
    if len(a) == 2 and a[0] == "save":
        return save(a[1])
    if len(a) == 2 and a[0] == "has":
        import server
        return 0 if server.windows_read_password(a[1]) else 1
    if a in (["test"], ["register"], ["uninstall"]):
        return {"test": test, "register": register, "uninstall": uninstall}[a[0]]()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
