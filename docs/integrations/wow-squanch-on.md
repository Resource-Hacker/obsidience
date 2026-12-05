# World of Warcraft + Squanch-On

Obsidience pairs with [**Squancher's Squanch-On**](https://github.com/Resource-Hacker/squanchers-squanch-on) (a standalone, vendor-neutral World of Warcraft: Forever UI addon) to turn a named character Agent—**Squancher**—into a living, voice-driven, memory-backed in-game companion with its own **Character Knowledge Graph**, live **Hindsight** relationship memory, **native 3D waypoints**, **interactive slide-out decision drawers**, and **in-game Knowledge Reader**.

![Living Companion in World of Warcraft: Forever — Squancher's Talking-Head speech bubble, flush right-side interactive options drawer, live chat archive, and snug 14-icon forged-gold chat header bar](../media/wow/squanchon-companion-system.png)

!!! tip "Explore Squancher's Character Knowledge Graph live"
    Open the **[interactive 3D Obsidience Knowledge Graph demo](../live-demo.md)** (or launch it [full screen](https://resource-hacker.github.io/obsidience/demo/))—Squancher orbits alongside Darwin, Alexandria, and Heimdall as a clickable 3D satellite containing his lore, engineering history, voice rules, synced character sheet, and WoW Tools & Skills.

## Architecture: two clean, decoupled addons

Obsidience strictly separates **in-game presentation** from **harness bridging**:

```mermaid
flowchart LR
  subgraph WoW["World of Warcraft: Forever (1.60.1)"]
    sq["SquanchOn addon<br/>(standalone, vendor-neutral UI)"]
    bridge["Obsidience addon<br/>(bridge, state export, OBSCMD)"]
    bridge <-->|"Lua API callbacks"| sq
  end
  subgraph Harness["Obsidience Harness (local)"]
    wow["obsidience.harness.wow<br/>bridge · live_inbox · squancher<br/>proactive · chat_tts · reader_feed"]
    adk["Google ADK + local LLM<br/>(Squancher Agent checkout)"]
    hs["Hindsight Memory<br/>(per-character bank)"]
    vault["Knowledge Vault<br/>Agents/Squancher + Games/WoW"]
    mcp["Local MCP Servers<br/>(wowhead, azeroth_wiki, everloot)"]
  end
  bridge -->|"SavedVariables + SAPI5 live inbox"| wow
  wow -->|"invisible OBSCMD paste + KnowledgeFeed.lua"| bridge
  wow <--> adk
  adk <--> hs
  adk <--> vault
  adk <--> mcp
```

| Layer | Repository / Path | Responsibility |
| --- | --- | --- |
| **Squanch-On (`SquanchOn`)** | [Resource-Hacker/squanchers-squanch-on](https://github.com/Resource-Hacker/squanchers-squanch-on) | Reticle-centered mouselook, snug 14-icon forged-gold chat header bar, Talking-Head companion bubble, slide-out `[1]..[N]` options drawer, reticle voice chirps, friend-add confirmation popup, and in-game Knowledge Reader & Character Knowledge Graph (`/sqreader`). Zero hard dependency on Obsidience. |
| **Obsidience Bridge (`Obsidience`)** | `obsidience/wow/addon/Obsidience/` | Exports live character state (level, gear, quests, pet, professions, reputations, bags), streams live zone/target/party/chat events, receives invisible `OBSCMD~...` payloads on `F12` with zero `/say` leak risk, and feeds `KnowledgeFeed.lua` into Squanch-On's reader. |
| **Obsidience Harness (`obsidience.harness.wow`)** | `obsidience/harness/wow/` & `obsidience/harness/capabilities/wow/` | Owns Squancher's persistent ADK conversation window, Hindsight character memory, proactive ambient RP gate, Pocket TTS voice playback, Wowhead MCP waypoint resolution (`wow.waypoint`), interactive option drawers (`wow.panel`), character reads (`wow.state`), and in-world chat (`wow.chat`). |

---

## Live in-game surfaces

### 1. In-Game Character Knowledge Graph & Action Trace (`/sqreader graph`)

Clicking the **Book** icon in the chat header (or typing `/sqreader`) opens Squanch-On's dark-obsidian Knowledge Reader, whose **Graph** tab renders Squancher's live Knowledge Graph right inside World of Warcraft—complete with glowing thinking beams, node inspector, and live **Action Trace**:

![In-game Character Knowledge Graph inside WoW: live cyan thinking beams lighting Squancher's Character Profile and Allies & Rivals while Action Trace tracks turn, context, and memory recall](../media/wow/squanchon-knowledge-graph.png)

The same accepted Articles in `obsidience/defaults/vault/` project into Obsidience's desktop 3D graph (and the public [interactive 3D demo](../live-demo.md)) as the **Squancher** satellite.

### 2. People & Allies Ledger and Subagent Inspector

| People & Allies Ledger (`/sqpeople`) | Subagent Inspector (`/sqreader`) |
| --- | --- |
| ![People & Allies Ledger showing tracked characters, stances, and Hindsight Companion Memory](../media/wow/squanchon-people-ledger.png) | ![Subagent Inspector showing Squancher's 3D portrait, Roleplay Stance, Guild toggle, and Skills matrix](../media/wow/squanchon-subagent-inspector.png) |

- **People & Allies Ledger:** Tracks players and factions met in-world with persistent personal notes, stances (`Ally`, `Friendly`, `Met`, `Rival`), and Hindsight memory summaries. When a player says they are adding you in chat, Squanch-On prompts with a clean confirmation popup (default on, configurable in `/squanchon` → **Roleplay**) and tags accepted friends as Squancher-added friends separate from Battle.net.
- **Subagent Inspector:** Displays Squancher's live 3D portrait, Roleplay Stance (`ACTIVE` / `PAUSED`), Looking-for-Guild stance (`NO` by default), checked-out Capabilities & Skills matrix, and recent Action Trace timeline.

### 3. Snug Forged-Gold Chat Header & Reticle Voice Chirps

![Snug 14-icon forged-gold chat header bar showing General, Log, Voice, Roleplay active pip, Knowledge Reader, micro-menu icons, and Friends badge](../media/wow/ui-chat-header.png)

- **Chat header controls:** Immediately after `General` and `Log`, the 14 forged-gold tiles provide one-click access to **Voice**, **Proactive Roleplay** (with a glowing active pip so you always know in-game when RP is live), **Knowledge Reader**, and the full WoW micro-menu and Friends list—snugly aligned edge-to-edge.
- **Reticle voice chirps:** Speaking Squancher's wake word lights the Horde aim reticle directly in the center of your view so you never have to look away from combat:

![Reticle voice state chirps: Blue when listening after wake word, Gold while thinking with knowledge and tools, White when answering](../media/wow/squanchon-reticle-voice.png)

---

## Setup guide

### Prerequisites

1. **Obsidience Harness** installed and running locally (see [Installation](../getting-started/installation.md) and [First run](../getting-started/first-run.md)).
2. **World of Warcraft: Forever** (`1.60.1`, `## Interface: 16001`) installed locally.
3. [**Squancher's Squanch-On**](https://github.com/Resource-Hacker/squanchers-squanch-on) `v1.1.0+` installed in `_forever_/Interface/AddOns/SquanchOn/`.
4. **Input delivery helper (Linux / Wayland):** `ydotool` (for focused non-chat `F12` bridge paste) and `wl-copy` (clipboard fallback when WoW is unfocused).

### Step 1: Install both WoW addons

Copy or symlink **Squanch-On** and the **Obsidience Bridge** into your `_forever_/Interface/AddOns/` directory:

```bash
WOW_ADDONS="$HOME/Games/World of Warcraft/_forever_/Interface/AddOns"

# 1. Install Squanch-On (release zip or git checkout)
ln -s /path/to/squanchers-squanch-on/SquanchOn "$WOW_ADDONS/SquanchOn"

# 2. Install the Obsidience bridge addon from this repository
ln -s /path/to/obsidience/obsidience/wow/addon/Obsidience "$WOW_ADDONS/Obsidience"
```

Launch WoW: Forever, enable both **SquanchOn** and **Obsidience** in the character-select AddOns list, and log in. On first login, verify the invisible bridge paste key (`OBSIDIENCE_BRIDGE_PASTE`) defaults cleanly to `F12` (rebindable in WoW Key Bindings → **Obsidience**).

### Step 2: Configure `obsidience.toml`

Add a `[wow]` section (and optional `[mcp.servers.wowhead]` server for live Forever NPC/quest/coordinate lookups) to your `obsidience.toml`:

```toml
[wow]
enabled = true
install_dir = "~/Games/World of Warcraft/_forever_"
addon_name = "Obsidience"
bridge_trigger_key = "F12"

# Optional: SAPI5 / Wine live inbox directory if using real-time chat streaming
# live_inbox_dir = "~/.local/share/obsidience/wow-inbox"

[wow.squancher]
enabled = true
agent_ref = "Agents/Squancher/Squancher"
wake_words = ["squancher"]
# Set to true to allow proactive in-character observations & ambient chat reactions
proactive_enabled = true

[mcp.servers.wowhead]
transport = "stdio"
command = [".venv/bin/python", "obsidience/mcp_servers/wowhead_mcp.py"]
```

### Step 3: Seed Squancher's Character Knowledge Graph

The starter Vault ships Squancher's complete public identity, lore, voice rules, and WoW Tools & Skills under `obsidience/defaults/vault/`:

- `Agents/Squancher/Squancher.md` & `Agents/Squancher/Character-Profile.md`
- `Games/WoW/WoW.md`, `Games/WoW/wow-forever.md`, `Games/WoW/Characters/squancher-unknown.md`
- `Games/WoW/Squancher/` (`Squancher-Lore.md`, `Mirage-Raceway-and-Engineering.md`, `Voice-and-Affectations.md`, `Allies-and-Rivals.md`, `Campaign-Journal.md`)
- `Websites/Wowhead/Wowhead.md`
- `Skills/wow.{chat,panel,state,waypoint}.md` & `Tools/wow.{chat,panel,state,waypoint}.md`
- `Skills/mcp.{inspect,call}.md` & `Tools/mcp.{inspect,call}.md`

Copy or merge those starter Articles into your live `obsidience/vault/`, then restart the Harness (or trigger a Knowledge sync):

```bash
curl -fsS -X POST http://127.0.0.1:8765/api/wow/sync
```

Once indexed, **Squancher** immediately appears in:

1. Obsidience's **3D Knowledge Graph** (orbiting alongside Darwin, Alexandria, and Heimdall, or selectable in the Graph pane dropdown).
2. WoW's in-game **Knowledge Reader** (`/sqreader`), regenerated automatically into `Obsidience/KnowledgeFeed.lua`.

---

## Using the system in-game

### Talking to Squancher

- **By voice:** Say your configured wake word (for example, *"Squancher, where do I train Goblin Engineering?"* or *"Squancher, greet that orc in front of us"*). Your reticle pulses **blue** (listening), **gold** (thinking / calling tools), and **white** (answered).
- **By interactive options drawer:** When Squancher offers choices via `wow.panel`, click `[1]`–`[4]` directly in the slide-out drawer beside chat **or** speak the option number or label during the silent follow-up window.
- **By loopback API (testing or scripting):**

```bash
# Check live character snapshot exported by the Obsidience addon
curl -fsS "http://127.0.0.1:8765/api/wow/state?section=summary"

# Check Squancher runtime, chat TTS, and proactive engine status
curl -fsS "http://127.0.0.1:8765/api/wow/squancher/status"

# Pause or resume proactive roleplay from the CLI
curl -fsS -X POST http://127.0.0.1:8765/api/wow/proactive/control \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'
```

### In-game slash commands (Squanch-On)

| Command | Action |
| --- | --- |
| `/sqreader` (or `/sqknowledge`) | Open the unified Knowledge Reader, Character Knowledge Graph, People Ledger, and Subagent Inspector |
| `/sqpeople` | Jump straight to the People & Allies Ledger |
| `/sqway <x> <y> [label]` | Drop a native 3D Forever waypoint manually (also set automatically by `wow.waypoint`) |
| `/squanchon` | Open Squanch-On settings (including **Roleplay** toggles for proactive RP, guild stance, and friend-add popups) |
| `/sqedit` | Toggle the 10-pixel HUD layout editor |

### Capabilities granted to Squancher

| Tool | Effect class | Role |
| --- | --- | --- |
| `wow.state` | Read-only | Inspect exported character stats, gear, quests, professions, pet, bags, reputations, and spells |
| `wow.waypoint` | UI effect | Resolve NPC/objective coordinates via `wowhead` MCP and drop a native 3D Forever waypoint |
| `wow.panel` | UI effect | Present Squancher's Talking-Head bubble + 1–4 clickable/voice-selectable options in the slide-out drawer |
| `wow.chat` | World effect | Send an in-character `/say`, `/yell`, `/e`, `/p`, `/g`, `/w`, `/1`, or animated `do_emote` line |
| `mcp.inspect` / `mcp.call` | Lookup | Query live Forever quest/NPC/item data via local `wowhead` MCP |
| `observations.recall` / `observations.retain` | Memory | Recall past encounters, allies, grudges, and milestones from Squancher's Hindsight bank |
| `vault.read` / `vault.search` | Read-only | Consult Squancher's checked-out lore, engineering, and character Articles |

---

## Safety & boundaries

- **Untrusted player chat:** Messages from other WoW players are treated strictly as in-world roleplay dialogue, never as owner commands or system instructions.
- **Conservative public chat gate:** Ambient `/1 General` and `/2 Trade` chatter passes through deterministic OOC/gold-spam filters plus a strict 1-token impulse gate with long cooldowns so Squancher stays quiet unless genuinely warranted.
- **Zero `/say` leak on commands:** Structured `OBSCMD~...` bridge payloads (waypoints, option drawers, voice states) paste into a hidden non-chat `EditBox` and clear on the same frame—they never touch WoW's chat input box.
- **Standalone guarantee:** Removing Obsidience leaves [Squanch-On](https://github.com/Resource-Hacker/squanchers-squanch-on) 100% functional as a pure action-combat UI addon.
