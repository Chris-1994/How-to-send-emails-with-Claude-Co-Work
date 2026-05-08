# Gmail MCP for Claude Desktop

Send emails from Gmail through Claude. Local Python MCP server, OAuth via Google. Tokens stay on your machine.

**Tools exposed:** `send_email`, `send_with_attachments`, `reply_to_thread`, `schedule_send`, `list_scheduled`, `cancel_scheduled`, `whoami`, `search_threads`, `list_labels`, `create_label`, `apply_labels_to_thread`, `remove_labels_from_thread`, `apply_labels_by_query`.

---

## Quick start (≈ 5 minutes)

### 1. Get a Google OAuth client (one-time)

1. Open [console.cloud.google.com](https://console.cloud.google.com), create a project.
2. **APIs & Services → Library** → enable **Gmail API**.
3. **APIs & Services → OAuth consent screen** → **External** → fill in app name + your email → **Test users** → add your own Gmail address → Save.
4. **APIs & Services → Credentials → + Create credentials → OAuth client ID** → **Application type: Desktop app** → Create → **Download JSON**.

### 2. Drop the JSON into this folder

Just **drag `client_secret_xxxx.json` from your Downloads folder into `~/Desktop/Claude/gmail_mcp/`** in Finder, then rename it to `credentials.json`.

(Or do it from the terminal if you prefer:)

```bash
mv ~/Downloads/client_secret_*.json ~/Desktop/Claude/gmail_mcp/credentials.json
```

> **Required filename:** `credentials.json`. The setup script won't find it under any other name.

### 3. Run the installer

```bash
cd ~/Desktop/Claude/gmail_mcp
bash setup.sh
source .venv/bin/activate
python server.py --auth-only
# (browser opens, click through, approve scopes)
```

`setup.sh` creates the venv, installs dependencies, kicks off OAuth, and wires the server into Claude Desktop's config. The follow-up `python server.py --auth-only` is a safety net — if anything went sideways during the consent flow (browser closed early, stale token from a previous run, etc.) this re-runs it cleanly.

### 4. Restart Claude Desktop

Cmd-Q Claude Desktop (full quit, not just close the window) and reopen.

Ask in a fresh conversation: *"What's my Gmail address?"* — Claude will call `whoami` and confirm everything is wired up.

---

## How it works

`server.py` is a Python MCP server. Claude Desktop launches it as a subprocess and talks to it over stdio. Inside the server:

- OAuth consent runs once via `google-auth-oauthlib`; the refresh token is saved to `token.json` next to `server.py`.
- `send_email` / `send_with_attachments` build a MIME message with `email.message.EmailMessage` and POST it to the Gmail API.
- `reply_to_thread` reads the parent thread's headers and sets `In-Reply-To`, `References`, and `threadId` so Gmail keeps the conversation threaded.
- `schedule_send` writes to a small SQLite file (`schedule.db`); a background thread polls every ~20 s and sends due messages.

Everything is in one folder — `credentials.json`, `token.json`, `schedule.db`, the venv, the script. Move the folder, the whole integration moves with it (you just need to re-run `setup.sh` to update Claude Desktop's hard-coded paths).

---

## Caveats

- **Scheduled send only fires while the server is running**, which means while Claude Desktop is open. The scheduler retries on next start for any overdue messages, but it won't wake your machine.
- **Google's "unverified app" warning** is expected for OAuth clients you create yourself. Click *Advanced → Go to [project] (unsafe)*. It's your own client; the warning is just because Google hasn't reviewed it.
- **Multiple Gmail accounts**: clone the folder, set `GMAIL_MCP_DIR=/path/to/other/folder` in the Claude Desktop config's `env`, and run `setup.sh` from each.

## Revoking access

Visit [myaccount.google.com/permissions](https://myaccount.google.com/permissions). To start over, delete `token.json` and re-run `setup.sh`.

## Manual config (if you don't want to use setup.sh)

Add this to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "gmail-send": {
      "command": "/Users/<you>/Desktop/Claude/gmail_mcp/.venv/bin/python",
      "args": ["/Users/<you>/Desktop/Claude/gmail_mcp/server.py"]
    }
  }
}
```
