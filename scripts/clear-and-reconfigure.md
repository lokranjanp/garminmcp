# Refresh the Garmin MCP configuration

Use the full path returned by `which uv`. For Claude Desktop on macOS, edit
`~/Library/Application Support/Claude/claude_desktop_config.json`; for other MCP
clients, edit the corresponding MCP configuration.

Keep one `garmin` server entry and pin the repository URL to an explicit commit SHA:

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/Users/YOUR_USER/.local/bin/uv",
      "args": ["tool", "run", "--from", "git+https://github.com/lokranjanp/garminmcp@<COMMIT_SHA>", "garmin-mcp"],
      "env": {
        "GARTH_TOKEN": "<base64-token-from-export_garth_token.py>"
      }
    }
  }
}
```

Alternatively, use `GARTH_SESSION_PATH` with an absolute path to a saved Garmin
session instead of `GARTH_TOKEN`. See the [README](../README.md).

After updating the configuration, fully quit and reopen the MCP client so it starts a
new server process and discovers the current 11 read-only tools.

For a local checkout, install with `uv sync --locked` and use this command and
argument list in the server entry:

```json
{
  "command": "/FULL/PATH/TO/uv",
  "args": ["run", "--locked", "--directory", "/FULL/PATH/TO/garmin_mcp", "garmin-mcp"]
}
```

If startup fails, check the client's latest MCP logs. Claude Desktop logs on
macOS are under `~/Library/Logs/Claude/`. Confirm the command, repository URL or
checkout path, and authentication settings match your configuration.
