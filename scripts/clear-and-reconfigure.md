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
        "GARMIN_PERSONAL_API_KEY_FILE": "/Users/YOUR_USER/.config/garmin/connect-personal-api-key"
      }
    }
  }
}
```

See the [README](../README.md) for Personal API key setup.
