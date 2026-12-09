# Stash-MCP for Claude Code

The plugin connects Claude Code to a running Stash-MCP server and installs the `stash-mcp-usage` skill. The skill covers finding documents, editing with version checks and using the tools available on each server.

## Install and connect

Start a Stash server or obtain its MCP endpoint from your operator. For a local checkout, `docker compose up -d` starts the default service on loopback. [Server setup](../../README.md#quick-start)

1. Set `STASH_MCP_URL` in the environment that launches Claude Code. Supply the **complete MCP endpoint**, including `/mcp`. For an authenticated deployment, use its public HTTPS URL.

   ```bash
   export STASH_MCP_URL=https://stash.example.org/mcp
   ```

   For the default unauthenticated local server, use `http://localhost:8000/mcp`.

2. In Claude Code, add the marketplace and install the plugin.

   ```text
   /plugin marketplace add dylanturn/Stash-MCP
   /plugin install stash-mcp@stash-mcp-marketplace
   ```

   To try an unmerged checkout, add its local repository path as the marketplace in the first command.

3. Open `/mcp` in Claude Code and select the plugin's Stash connection. If the deployment uses OAuth, authenticate with the configured identity provider. Deployments that require a pre-registered native client may need client-specific configuration from the operator. [OAuth setup](../../README.md#optional-oauth-for-http-clients)

## Connect with an MCP API key

For a key-only server or a headless client, configure a single HTTP connection that sends the key in the bearer header. The bundled plugin connection accepts a URL and provides no custom header. Choose the client-configured connection for this setup. To keep the usage guide in Claude Code, install the entire [skill directory](skills/stash-mcp-usage/) under `~/.claude/skills/stash-mcp-usage/` on its own, including `references/`.

Have your secret manager supply `STASH_MCP_API_KEY` to the client process. The following private MCP configuration lets Claude Code expand the environment variable when connecting. The file contains only the placeholder.

```json
{
  "mcpServers": {
    "stash": {
      "type": "http",
      "url": "https://stash.example.org/mcp",
      "headers": {
        "Authorization": "Bearer ${STASH_MCP_API_KEY}"
      }
    }
  }
}
```

Start Claude Code with `claude --mcp-config /path/to/private-mcp.json`. Keys authenticate MCP requests on the HTTPS endpoint. In a key-only deployment, the content REST API and browser UI are closed. When OAuth and API keys are both enabled, signed-in users can manage their own keys at `/ui/api-keys`. Operators can issue and revoke keys with the local CLI. [Server API key setup](../../README.md#mcp-api-keys)

## Available capabilities

Use the tools the connected server advertises. Every deployment supports browsing and reading. A read-only server omits content writes and transaction tools. Semantic search appears when the server has a search engine. Git history tools require a Git backend. A writable, Git-tracked server provides transaction tools for editing. The local stdio server remains a separate connection option for clients with filesystem access. [Connection options](../../README.md#connecting-mcp-clients)

A store can provide its own directory layout, templates and naming conventions in `.stash/SKILL.md`. The plugin's session-start hook reminds Claude to read it when starting a Stash task. The tool-use hooks remind Claude to keep the transaction ID and to use a targeted edit for partial-file changes.

## License

MIT
