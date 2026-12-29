#!/usr/bin/env python3
"""macOS and Linux: shows every network connection made by Ollama, mail_ai.py and server.py.
Run it in a second Terminal window while you ask questions. Stop with Control-C."""
import ipaddress, re, signal, socket, subprocess, sys, time

END = time.time() + float(sys.argv[1]) if len(sys.argv) > 1 else None
KNOWN = {}


def learn():
    for h in ("ollama.com", "registry.ollama.ai", "smtp.mail.yahoo.com", "imap.mail.yahoo.com"):
        try:
            for a in socket.getaddrinfo(h, None):
                KNOWN[a[4][0]] = h
        except OSError:
            pass


def run(*c):
    return subprocess.run(c, capture_output=True, text=True).stdout


def who(ip):
    if ipaddress.ip_address(ip).is_loopback:
        return "this computer"
    if ip not in KNOWN:
        learn()
    if ip in KNOWN:
        return KNOWN[ip]
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return "unknown"


signal.signal(signal.SIGTERM, signal.default_int_handler)
learn()
seen = {}
print("Watching the local AI (Ollama), mail_ai.py and server.py ...\n", flush=True)
try:
    while END is None or time.time() < END:
        pids = {}
        for ln in run("ps", "-axo", "pid=,command=").splitlines():
            pid, _, cmd = ln.strip().partition(" ")
            if "connections.py" in cmd:
                continue
            name = ("server.py" if re.search(r"python\S* .*server\.py", cmd, re.I) and "gns3_mcp" not in cmd
                    else "mail_ai.py" if re.search(r"(mail_ai|demo)\.py", cmd)
                    else "Ollama app" if "MacOS/Ollama" in cmd
                    else "local AI" if re.search(r"ollama", cmd, re.I) and not re.search(r"(ba|z)?sh |curl |osascript|sandbox-exec", cmd) else None)
            if name:
                pids[pid] = name
        if pids:
            pid = None
            for ln in run("lsof", "-nP", "-iTCP", "-a", "-p", ",".join(pids), "-Fpn").splitlines():
                if ln[0] == "p":
                    pid = ln[1:]
                elif ln[0] == "n" and "->" in ln:
                    ip, port = ln.split("->")[1].rsplit(":", 1)
                    ip = ip.strip("[]").split("%")[0]
                    local = ipaddress.ip_address(ip).is_loopback
                    key = (pids.get(pid), ip if not local else "127.0.0.1", port if port in {"993", "465", "443", "11434"} else "" if local else port)
                    if key not in seen:
                        seen[key] = 1
                        print(f"{time.strftime('%H:%M:%S')}  {key[0]:<11} -> {who(ip)}  {key[1]}{':' + key[2] if key[2] else ''}", flush=True)
        time.sleep(.15)
except KeyboardInterrupt:
    pass
out = sorted({who(k[1]) for k in seen})
print("\nConnected to: " + (", ".join(out) or "nothing"), flush=True)
