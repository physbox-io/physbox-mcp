# PhysBox: MCP

PhysBox: MCP is a Model Context Protocol (MCP) server that enables LLMs and MCP clients (such as Claude Code or Claude Desktop) to interact programmatically with the four simulation web applications in the browser:

| Application | Production URL | Description |
|---|---|---|
| **Volt** | [volt.physbox.io](https://volt.physbox.io) | SPICE circuit simulation (powered by NgSpice WASM in browser) |
| **Mesh** | [mesh.physbox.io](https://mesh.physbox.io) | Rigid-body physics simulation & OpenSCAD parametric CAD (powered by MuJoCo WASM) |
| **Etch** | [etch.physbox.io](https://etch.physbox.io) | 2D vector studio, CNC toolpathing & WebSerial GRBL controller |

All communication is handled via JSON over WebSockets directly to the web app in your browser—no browser automation or DOM scraping is needed.

### 🧠 The Only AI-Native Physical World Model
Unlike static code generation or offline file outputs, PhysBox gives AI agents an **interactive ground-truth world model**. LLMs execute 117 typed tool calls to observe spatial kinematics, circuit node waveforms, and G-code safety warnings, allowing them to self-correct designs iteratively.

---

## 💬 Example Agent Prompts for Claude Code & Cursor

Paste any of these prompts directly into your MCP-connected agent:

* **Volt (Electronics):**
  > *"Optimize the RC filter values in the active Volt schematic to achieve a 1 kHz cutoff frequency, then execute `circuit_run_sim` and plot the magnitude response."*
* **Mesh (3D Physics & CAD):**
  > *"Write an OpenSCAD parametric mounting bracket in Mesh with 4mm screw holes, run a MuJoCo collision stability check using `physics_check_collisions`, and export the Z-up STL."*
* **Etch (CNC & Laser):**
  > *"Import this vector SVG logo, apply 2-pass 3mm stepdown feeds for Plywood, check end mill safety warnings, and generate GRBL G-code."*
* **Your own workshop history** (needs a token — see below; no app has to be open):
  > *"What did I cut that walnut tray at in March?"*
  > *"Summarise last month's jobs — how much cutting time, and how many failed?"*
  > *"That engrave that alarmed out yesterday: what line did it stop on, and what was the feed?"*

---

## How It Works

PhysBox: MCP functions as a local companion server that establishes a WebSocket relay on port `3142`. 

When you open any of the simulation web apps, they connect directly to this WebSocket relay. When an MCP client executes a tool call, the command flows from the client to the companion server, gets forwarded to the active browser tab, and the results flow back.

```
MCP Client (e.g. Claude Desktop)
  └── spawns → physbox-mcp (stdio)
                 └── WebSocket Server (ws://localhost:3142)
                                ├── Volt
                                ├── Mesh
                                └── Etch
```

---

## Installation

Paste this to your coding agent (Claude Code, Codex, Cursor, Antigravity, or any other that can run commands on your computer):

> Read https://physbox.io/install-mcp.md and follow it to set up the PhysBox MCP server for me.

Then start a new session and open [Volt](https://volt.physbox.io), [Mesh](https://mesh.physbox.io) or [Etch](https://etch.physbox.io) in your browser. The page registers with the server as it loads.

---

## Usage & Setup

### 1. Install uv

To set it up by hand, install [uv](https://docs.astral.sh/uv/). The server runs through its `uvx` command, so there is no virtual environment to make and no Python to install. On Windows it runs natively; WSL is not needed.

```powershell
# Windows
winget install --id=astral-sh.uv -e
```

```bash
# macOS or Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Open a new terminal and download the server once. The first download can take longer than an MCP client waits for a server to start:

```bash
uvx --from physbox-mcp@latest python --version
```

`@latest` checks for a new release at each start, and uses the cached copy when there is no network.

### 2. Configure Your MCP Client

#### Claude Code

```bash
claude mcp add --scope user physbox-mcp -- uvx physbox-mcp@latest --stdio
```

#### Claude Desktop, Cursor, Antigravity and others

Add this to the client's MCP config: `%APPDATA%\Claude\claude_desktop_config.json` (Claude Desktop on Windows), `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), `~/.cursor/mcp.json`, or `~/.gemini/config/mcp_config.json`. VS Code uses `.vscode/mcp.json`, with `servers` in place of `mcpServers`.

```json
{
  "mcpServers": {
    "physbox-mcp": {
      "type": "stdio",
      "command": "uvx",
      "args": ["physbox-mcp@latest", "--stdio"]
    }
  }
}
```

If the client cannot find `uvx`, give its full path (`where.exe uvx` on Windows, `which uvx` elsewhere).

> **Developing from source?** Point `command` at your virtual environment's Python, with `"args": ["-m", "physbox_mcp.server", "--stdio"]`.

### 3. Run the Companion Server Manually (Optional)
If you are running the server in HTTP mode rather than Stdio, you can run:

```bash
# Starts HTTP server listening on port 3141 (default)
uvx physbox-mcp@latest
```

Or configure custom port parameters:
```bash
uvx physbox-mcp@latest --port=4000
```

---

## ☁️ Cloud Tools — your own job history

Everything above drives a **browser tab** over `ws://localhost:3142`. It needs no
account, no token and no configuration: open an app, and the tools work.

There is a second, smaller set that works the other way round. The `physbox_*`
tools read your PhysBox account over HTTPS, so they answer questions about jobs
that finished weeks ago — **with no app open at all**:

| Tool | What it answers |
|---|---|
| `physbox_whoami` | Which account these tools are authenticated as, and its tier. Call it first. |
| `physbox_find_runs` | *"What did I cut that walnut at in March?"* — searches job name, document and recorded settings. |
| `physbox_list_runs` | Every archived run, filtered by app, machine, outcome and date. |
| `physbox_get_run` | One run in full, including the progress/feed/spindle trace. |
| `physbox_runs_summary` | Run counts, cutting time, failure rate, materials over a range. |
| `physbox_get_run_gcode` | The program a run cut, when it was queued through PhysBox rather than streamed from a tab. |
| `physbox_list_documents` / `physbox_get_document` / `physbox_document_revisions` | Cloud-saved drawings, scenes and circuits, current or at an earlier revision. |
| `physbox_set_token` | Saves a token to this machine's config so future sessions need no environment variable. |

These need **PhysBox Pro**, because they read the run archive and the cloud
documents that Pro records. The 107 local tools above need nothing. If the
account is free, the tools say so explicitly — including that nothing was ever
archived for it — rather than returning an empty list that would read as *"you
never cut that"*.

### Setting it up

Mint a read token at [physbox.io/history.html](https://physbox.io/history.html)
and put it in the server's `env` block. This is the documented path because it is
the one thing that behaves identically on Windows, WSL, macOS and Linux:

```json
{
  "mcpServers": {
    "physbox-mcp": {
      "type": "stdio",
      "command": "uvx",
      "args": ["physbox-mcp@latest", "--stdio"],
      "env": {
        "PHYSBOX_API_TOKEN": "pbx_..."
      }
    }
  }
}
```

The token is **read-only**: it can read your runs and documents, and it cannot
drive a machine. Revoke it from the same page at any time — tokens are checked
per request, so revoking takes effect immediately.

Alternatively, hand the token to your agent once and ask it to call
`physbox_set_token`, which saves it to:

| Platform | Path |
|---|---|
| Windows | `%APPDATA%\physbox-mcp\credentials.json` |
| Linux / macOS | `~/.config/physbox-mcp/credentials.json` (honours `XDG_CONFIG_HOME`) |

Same shape as PhysBox Native's own config directory (`%APPDATA%\physbox-native`
/ `~/.config/physbox-native`), so if you have found one you can guess the other.

> **On WSL:** the server and your browser are effectively on two different
> machines, with two different home directories — only localhost forwarding makes
> the browser leg work at all. The token belongs on the **WSL side**, where
> `physbox-mcp` actually runs. This is exactly why the `env` block above is the
> recommended route rather than the file.

As a last resort, a signed-in app tab offers its own session to the server during
its handshake, so the cloud tools work with nothing configured while an app is
open. It is last on purpose: the relay has no origin check, and it binds
`127.0.0.1` only.

`PHYSBOX_API_URL` points the tools at a different API (`http://localhost:3000`
for local development).

---

## Development & Contribution
For instructions on local development, modifying schemas, extending tool definitions, and manual builds, please refer to [README_DEV.md](README_DEV.md).

---

## 📜 License
Distributed under the **PhysBox Permissive Public License (PPPL-1.0)**.

Free for personal, educational, research, and commercial use, including commercial
sale of anything you produce with it. Redistributing or hosting the software itself
as a standalone or competing product requires prior written authorization. See
[LICENSE](LICENSE) for full terms, including the machinery and hardware safety disclaimer.
