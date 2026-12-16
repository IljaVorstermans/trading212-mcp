# Trading 212 MCP (read-only)

Lets your AI assistant read your Trading 212 account: value, positions, pies, pending orders, order history, dividends and transactions. It has no code to place, change or cancel orders.

Works with any app that supports local (stdio) MCP servers, such as Claude Desktop, Claude Code or Hermes Agent.

**No third-party packages.** The whole server is one Python file that uses only Python's standard library. Nothing to `pip install`, and no dependency that can be hijacked or change under you. You can read everything that runs.

- **Read-only:** it only sends GET requests, to a fixed list of Trading 212 endpoints.
- **One destination:** it only connects to `live.trading212.com` or `demo.trading212.com`, and refuses redirects.
- **Your key stays out of the chat:** it is never logged or returned to the model.

What the assistant reads from your account does become part of your chat, so it goes to whichever AI provider you use. Unofficial, not made by Trading 212.

## Setup

1. Install Python 3 and download `t212_mcp.py`.
2. In Trading 212, go to Settings > API (Beta) > Generate API key. Turn on reading permissions only. Leave "Orders - Execute" and "Pies - Write" off. The secret is shown only once.
3. Add the server to your app's MCP settings, with your own path, key and secret. Many apps use this JSON format, inside `mcpServers`. Others, such as Hermes Agent, use the same values in their own config format:

```json
"t212": {
  "command": "python",
  "args": ["C:\\path\\to\\t212_mcp.py"],
  "env": {
    "T212_API_KEY": "your-key-id",
    "T212_API_SECRET": "your-secret"
  }
}
```

4. Restart the app completely.
5. Ask: "What's my Trading 212 account summary?"

On a Mac or Linux the command is usually `python3`.

For a demo account, add `"T212_ENVIRONMENT": "demo"` and use a key made in demo mode.

### Claude Desktop

The settings are in `claude_desktop_config.json`:

- **Windows:** `%APPDATA%\Claude`, or for the Microsoft Store version `%LOCALAPPDATA%\Packages\Claude_...\LocalCache\Roaming\Claude`
- **Mac:** `~/Library/Application Support/Claude`

## If an AI assistant helps you set this up

Let it add the config with the placeholders above, then fill in the key and secret in the file yourself. Don't paste them into a chat, and never commit them to this repo.

## License and credits

MIT, see `LICENSE`. Tool set and endpoint paths are based on [paulaigue/t212-mcp](https://github.com/paulaigue/t212-mcp) (MIT), see `THIRD_PARTY_NOTICES.txt`.
