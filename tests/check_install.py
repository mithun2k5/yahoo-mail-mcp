"""Windows only. Run after setup.ps1: checks the stored password, the Claude Desktop
settings, and that the server starts with the exact command Claude Desktop will use."""
import asyncio, json, os, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.pop("YAHOO_APP_PASSWORD", None); os.environ.pop("YAHOO_EMAIL", None)
import server
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

assert server.get_email() == "tester@yahoo.com", server.get_email()
assert server.get_password() == "abcdefghijklmnop", "wrong password came back"
print("password: stored and read back from Credential Manager")
assert "abcdefgh" not in (ROOT / "config.json").read_text(), "password is in config.json"

package = Path(os.environ["LOCALAPPDATA"]) / "Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude/claude_desktop_config.json"
classic = Path(os.environ["APPDATA"]) / "Claude/claude_desktop_config.json"
for p in (package, classic):
    d = json.loads(p.read_text(encoding="utf-8")); assert "yahoo-mail" in d["mcpServers"], p
    print("settings:", p)
d = json.loads(classic.read_text(encoding="utf-8"))
assert d["mcpServers"]["other"]["command"] == "C:\\caf\u00e9.exe" and d["theme"] == "dark", "existing settings changed"
print("existing settings: kept")


async def main():
    e = json.loads(package.read_text(encoding="utf-8"))["mcpServers"]["yahoo-mail"]
    async with stdio_client(StdioServerParameters(command=e["command"], args=e["args"])) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        names = sorted(t.name for t in (await s.list_tools()).tools)
        assert len(names) == 10, names
        out = (await s.call_tool("mail_audit", {})).content[0].text
        assert "No mailbox changes" in out, out
        print("server:", len(names), "tools:", ", ".join(names))
asyncio.run(asyncio.wait_for(main(), 90))
print("ALL OK")
