# Trading 212 MCP (read-only)

Lets Claude read your Trading 212 account: value, positions, pies, pending orders, order history, dividends and transactions. It has no code to place, change or cancel orders.

**No third-party packages.** The whole server is one Python file that uses only Python's standard library. Nothing to `pip install`, and no dependency that can be hijacked or change under you. You can read everything that runs.

- **Read-only:** it only sends GET requests, to a fixed list of Trading 212 endpoints.
- **One destination:** it only connects to `live.trading212.com` or `demo.trading212.com`, and refuses redirects.
- **Your key stays out of the chat:** it is never logged or returned to the model.

What Claude reads from your account does become part of your Claude chat. Unofficial, not made by Trading 212.

## Setup

1. Install Python 3 and download `t212_mcp.py`.
2. In Trading 212, go to Settings > API (Beta) > Generate API key. Turn on reading permissions only. Leave "Orders - Execute" and "Pies - Write" off. The secret is shown only once.
3. Add this to `mcpServers` in `claude_desktop_config.json`, next to any servers already there. Use your own path, key and secret:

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

4. Quit Claude Desktop completely and open it again.
5. Ask: "What's my Trading 212 account summary?"

On Windows the config file is in `%APPDATA%\Claude`, or for the Microsoft Store version in `%LOCALAPPDATA%\Packages\Claude_...\LocalCache\Roaming\Claude`. On a Mac it is in `~/Library/Application Support/Claude`, and the command is usually `python3`.

For a demo account, add `"T212_ENVIRONMENT": "demo"` and use a key made in demo mode.

## If Claude helps you set this up

Let Claude add the config with the placeholders above, then fill in the key and secret in the file yourself. Don't paste them into a chat, and never commit them to this repo.

## License and credits

MIT, see `LICENSE`. Tool set and endpoint paths are based on [paulaigue/t212-mcp](https://github.com/paulaigue/t212-mcp) (MIT), see `THIRD_PARTY_NOTICES.txt`.
