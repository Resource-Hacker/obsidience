---
type: tool
title: wow.chat
description: Send one in-character World of Warcraft Forever chat line or emote via
  the Obsidience addon (action:'say'|'yell'|'emote'|'party'|'raid'|'guild'|'whisper'|'channel'|'do_emote',
  text up to 250 chars or emote token, optional target player name, '@target', or
  numeric channel index like '1' for /1 General). Delivered via hardware-event Enter
  with zero chat-box leak.
obsidience:
  binding: capability:wow.chat
  source: obsidience/harness/capabilities/wow/chat.py
---

## Runtime

Sends one in-character chat line or emote into the live World of Warcraft: Forever (`16001`) client through the `Obsidience` companion addon (`Bridge.lua` + `Chat.lua`).

- **Channels (`action`):** `say` (`/s`), `yell` (`/y`), `emote` (`/e` custom RP action), `party` (`/p`), `raid` (`/ra`), `guild` (`/g`), `whisper` (`/w`, passing `target` player name or `"@target"` for the current player target), `channel` (`/1` General, `/2` Trade, etc., passing numeric `target` such as `"1"` for General — defaults to `"1"`, alias `general`), or `do_emote` (standard Blizzard animated emote token such as `WAVE`, `TAUNT`, `LAUGH`, `RUDE`, `SALUTE`, `BOW`, `CHEER`, `ROAR`, `FLEX`, `DANCE`).
- **Hardware-event delivery:** Copies `OBSCMD~CHAT~...~END` (or `OBSCMD~EMOTE~...~END`), injects `F12` → `Ctrl+V` → `Enter` into the Obsidience addon's invisible non-chat EditBox so `SendChatMessage`/`DoEmote` runs strictly inside Blizzard's `OnEnterPressed` hardware event, then restores clipboard and window focus.
