# Gemini CLI

1. Install the client with the MCP extra, in the folder of README.md (see its "Quick start"):

   ```bash
   pip install -e "run[mcp,media]"
   ```

2. Add the server to `~/.gemini/settings.json` (or the project's
   `.gemini/settings.json`):

   ```json
   {
     "mcpServers": {
       "aubg": {
         "command": "aubg",
         "args": ["mcp"],
         "env": {
           "AUBG_API_KEY": "<your participant key>",
           "AUBG_BASE_URL": "<base URL given with your key>"
         },
         "timeout": 120000
       }
     }
   }
   ```

3. Start Gemini CLI in an empty working directory, check the server with
   `/mcp`, and give it the task card from `agent_task_card.md`.
