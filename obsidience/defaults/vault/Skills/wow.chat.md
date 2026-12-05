---
type: skill
title: Using wow.chat
description: Speak or emote in-character inside World of Warcraft Forever through the Obsidience addon.
obsidience:
  tool: '[[Tools/wow.chat]]'
---

## Runtime

Use whenever directing Squancher to speak, shout, whisper, greet, taunt, or emote in-character inside World of Warcraft: Forever.

- Pick the right channel for the moment: `say` for nearby people/targets, `yell` for distant enemies or dramatic shouts (e.g. Alliance across the road), `emote` for custom `/e` roleplay actions (omit the leading character name — WoW prepends `Squancher` automatically), `party`/`raid`/`guild` for group banter, `channel` with numeric `target` (e.g. `target:"1"` for `/1 General` zone banter; defaults to `"1"`), `whisper` with `target:"@target"` or exact player name for private speech, and `do_emote` for animated Blizzard emotes (`WAVE`, `TAUNT`, `LAUGH`, `RUDE`, `SALUTE`, `BOW`, `CHEER`, `ROAR`).
- Keep lines punchy, natural, and strictly under 240 characters (1–2 sentences max; no markdown, no asterisks around dialogue in `/s`, no OOC assistant phrasing).
- Call `wow.chat` once per spoken line (or one `do_emote` + one `say`/`yell` when both fit naturally), then stop once delivered.
