# Yahoo Mail with a local AI model

Ask questions about your Yahoo email with an AI model that runs on your own Mac.
No cloud AI and no API key.

```
You -> mail_ai.py -> Ollama (Gemma 4, on your Mac)
           |
        server.py -> Yahoo Mail (IMAP, port 993)
```

It can list, read, move and delete email (delete means: move to Trash).
It cannot send email or delete anything permanently.

## You need

- macOS 14 or newer. Tested on a MacBook with an M3 chip and 8 GB memory
- Python 3.10 or newer
- A Yahoo **app password**: <https://login.yahoo.com/account/security>

## Install

Run these in the project folder:

```bash
bash setup.sh             # Yahoo address and app password (saved in the macOS Keychain)
bash local-ai/setup.sh    # Ollama and the model, about 4.3 GB
bash local-ai/start.sh    # start the AI and the chat
```

`setup.sh` also adds the Yahoo Mail server to the settings of Claude Desktop. The local AI
does not use that. Claude Desktop does not have to be installed.

## Try it safely first

This makes a Yahoo folder called `AI-Demo` with 10 invented emails. No other folder changes.

```bash
venv/bin/python local-ai/demo_folder.py
bash local-ai/start.sh -f AI-Demo
```

Then ask:

- Show my unread emails from this week
- Summarize the email from Sarah. Does it need a reply?
- How much is the electricity bill, and when is it due?
- Summarize the email about the prize
- Move the two bills to the Bills folder
- Delete the two Tech Weekly newsletters

With `-f`, the AI sees only that folder and its subfolders. Without it, it uses your Inbox.

## What stays on your Mac

`start.sh` closes the Ollama app and starts the Ollama server again inside a macOS network
block (`sandbox-exec`). The AI can then reach only your own Mac. If the block does not work,
`start.sh` stops. The mail server connects to Yahoo, because your email is stored there.

See it yourself. Run this in a second Terminal window while you ask questions:

```bash
venv/bin/python local-ai/connections.py
```

Open the Ollama app again when you need it for something else. The normal app can go online,
for example to download updates.

## Safety

- Every move and delete shows you the emails first and needs `y`. The script asks, not the model,
  so an email with hidden instructions for the AI cannot skip the question.
- The script refuses an Ollama address that is not your own computer, and cloud models.

## Limits

- The model is small and can be wrong. Open important emails yourself.
- Our six test requests took 12 to 35 seconds each.
- It reads the first 5,000 characters of an email and lists up to 20 emails at a time.
- Close virtual machines and large apps first. The model needs the memory.

Settings: `MAIL_MODEL` (another Ollama model) and `MAIL_CTX` (default 8192).
