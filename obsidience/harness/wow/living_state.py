"""SillyTavern-inspired living roleplay engine for Squancher (WoW: Forever).

Fuses proven SillyTavern/RisuAI RP architectures with Obsidience's in-process
Knowledge Engine, Wikilink Graph, and Hindsight Entity/Memory Graph at near-zero
turn latency:
1. Gemma-4 Comedy Sampling Profile (Temperature + Min-P + DRY + XTC)
2. Continuous Dynamic Emotion & Silliness Axes with Exponential Time Decay
3. Guided Comedy Beat Director (non-repeating rotating comedic lenses) &
   Persistent Running-Gag / Active-Bit Ledger (MVU Tracker pattern)
4. Few-Shot `mes_example` Comedic Voice Anchors (Depth-0 calibration)
5. Hybrid World Info / Lorebook:
   - Deterministic entries (primary + secondary + negative keys, probability,
     1-hop recursion, sticky turns, cooldown turns)
   - Live Obsidience Knowledge Engine (`INDEX.fts` + `INDEX.vector` + 1-hop
     wikilink graph over `Games/WoW/`) with per-article sticky/cooldown
6. BetterSimTracker + Hindsight Entity Graph & Mental-Model Dossier Bridge
7. Zero-LLM Expression / 3D Portrait Animation Classifier
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import CONFIG
from ..knowledge.vault import _atomic_write
from .live_inbox import chat_entry_is_fresh

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 1. SillyTavern-tuned llama.cpp Gemma-4 Comedy Sampling (Min-P + DRY + XTC)
# ---------------------------------------------------------------------------
# XTC gently suppresses predictable top-1 clichés ("grumpy orc bark") so Gemma
# reaches for weirder, funnier phrasing while Min-P + DRY keep delivery sharp.

SQUANCHER_RP_SAMPLING: dict[str, Any] = {
    "temperature": 0.88,
    "min_p": 0.05,
    "repeat_penalty": 1.04,
    "dry_multiplier": 0.8,
    "dry_base": 1.75,
    "dry_allowed_length": 2,
    "dry_penalty_last_n": 1024,
    "dry_sequence_breakers": ["\n", ":", '"', "*"],
    "xtc_probability": 0.18,
    "xtc_threshold": 0.12,
}

# Tighter grounded preset for quest/navigation/gear/lore lookups and non-chat proactive tips.
# Strictly uses keys from adk/model.py's 12-key SAMPLING_OVERRIDE whitelist.
SQUANCHER_GROUNDED_SAMPLING: dict[str, Any] = {
    "temperature": 0.52,
    "min_p": 0.05,
    "repeat_penalty": 1.03,
    "dry_multiplier": 0.4,
    "dry_base": 1.75,
    "dry_allowed_length": 3,
    "dry_penalty_last_n": 512,
    "dry_sequence_breakers": ["\n", ":", '"', "*"],
    "xtc_probability": 0.0,
    "xtc_threshold": 0.12,
}

_GROUNDED_QUERY_RE = re.compile(
    r"\b(?:"
    r"where\s+is|where\s+are|where's|how\s+do\s+i|how\s+to|"
    r"what\s+quest|which\s+quest|turn\s+in|hand\s+in|"
    r"waypoints?|map|coords?|coordinates|navigate|navigation|"
    r"explain|check|look\s+up|search|remember|who\s+is|who's|"
    r"talents?|spec|gear|stats?|bags?|inventory|quests?"
    r")\b",
    re.I,
)


def _copy_sampling(preset: dict[str, Any]) -> dict[str, Any]:
    return {k: (list(v) if isinstance(v, list) else v) for k, v in preset.items()}


def select_sampling_preset(
    *,
    source: str,
    user_text: str,
    is_proactive: bool = False,
    is_chat_rp: bool = False,
    has_panel_followup: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Select RP vs grounded sampler preset based on turn mode and query intent."""
    src = str(source or "").strip().lower()
    if is_chat_rp or src == "proactive_chat":
        return "rp", _copy_sampling(SQUANCHER_RP_SAMPLING)
    if has_panel_followup or (is_proactive and not is_chat_rp):
        return "grounded", _copy_sampling(SQUANCHER_GROUNDED_SAMPLING)
    txt = " ".join(str(user_text or "").split())
    if txt and _GROUNDED_QUERY_RE.search(txt):
        return "grounded", _copy_sampling(SQUANCHER_GROUNDED_SAMPLING)
    return "rp", _copy_sampling(SQUANCHER_RP_SAMPLING)

# ---------------------------------------------------------------------------
# 2. Emotional & Silliness Axes (0.0..1.0) with Natural Exponential Decay
# ---------------------------------------------------------------------------

_EMOTION_BASELINES: dict[str, float] = {
    "mischief": 0.78,       # Playful chaotic prankster / shit-stirring energy
    "absurdity": 0.74,      # Florida-Man swamp-science & unhinged tall-tale logic
    "swagger": 0.66,        # Goofy overconfident bravado (never stuck at 1.0)
    "fondness": 0.84,       # Gruff secret-softie loyalty to Squanchy & allies
    "greed": 0.56,          # Half-baked get-rich-quick / loot / engineering schemes
    "restlessness": 0.34,   # Itch to stir up goofy trouble when idling
    "bloodlust": 0.34,      # Combat hype (rises on real fights, decays fast)
    "irritation": 0.14,     # Low baseline so he's playful, not a grumpy scold
}
_EMOTION_HALF_LIFE_S: dict[str, float] = {
    "mischief": 900.0,
    "absurdity": 900.0,
    "swagger": 600.0,
    "irritation": 360.0,
    "bloodlust": 360.0,
    "fondness": 1800.0,
    "greed": 720.0,
    "restlessness": 1200.0,
}

_EVENT_EMOTION_DELTAS: dict[str, dict[str, float]] = {
    "level_up":            {"swagger": +0.20, "mischief": +0.16, "absurdity": +0.14, "irritation": -0.15, "restlessness": -0.15},
    "loot_upgrade":        {"swagger": +0.14, "greed": +0.22, "absurdity": +0.12, "irritation": -0.10},
    "quest_turned_in":     {"swagger": +0.10, "greed": +0.12, "mischief": +0.10, "irritation": -0.10},
    "quest_ready":         {"greed": +0.14, "restlessness": +0.10, "mischief": +0.08},
    "pet_dead":            {"irritation": +0.44, "bloodlust": +0.36, "fondness": +0.16, "mischief": -0.25},
    "player_resurrected":  {"absurdity": +0.22, "mischief": +0.12, "irritation": +0.12, "swagger": -0.10},
    "close_call":          {"bloodlust": +0.26, "absurdity": +0.18, "swagger": +0.10},
    "zone_enter":          {"absurdity": +0.12, "mischief": +0.10, "restlessness": -0.14},
    "subzone_enter":       {"absurdity": +0.06, "restlessness": -0.06},
    "talent_point":        {"greed": +0.16, "absurdity": +0.10},
    "chat_mention":        {"mischief": +0.16, "absurdity": +0.12, "restlessness": -0.10},
    "social_mention":      {"mischief": +0.16, "absurdity": +0.12, "restlessness": -0.10},
    "chat_thread":         {"mischief": +0.10, "absurdity": +0.08, "restlessness": -0.08},
    "idle_scheme":         {"restlessness": +0.16, "absurdity": +0.12, "greed": +0.10},
}

# ---------------------------------------------------------------------------
# 3. SillyTavern "Guided Generations" — Rotating Comedic Lenses (Depth-0)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ComedyLens:
    uid: str
    label: str
    cue: str
    requires_squanchy_clear: bool = False


_COMEDY_LENSES: tuple[ComedyLens, ...] = (
    ComedyLens(
        uid="swamp_science",
        label="Swamp-Science Logic",
        cue="Explain or react using hilariously confident Swamp of Sorrows / gator-wrestling / redneck-orc logic as if it's peer-reviewed science.",
    ),
    ComedyLens(
        uid="petty_contrast",
        label="Petty Overreaction / Deadpan Contrast",
        cue="Treat trivial nonsense (a sleeping bag, boots, lukewarm cactus juice, someone's haircut) like a federal crime, or treat real danger like a mild inconvenience.",
    ),
    ComedyLens(
        uid="tall_tale",
        label="Unhinged Tall Tale",
        cue="Casually drop one wildly implausible, ridiculously specific past stunt (crocolisks, rocket skiffs, questionable recipes) like it's completely normal.",
    ),
    ComedyLens(
        uid="accidental_genius",
        label="Accidental Genius Slip-Up",
        cue="Let a suspiciously sharp math, engineering, or tactical calculation slip out, then immediately scramble to play it off with goofy dumb-orc bravado.",
    ),
    ComedyLens(
        uid="scam_paranoia",
        label="Goblin/Gnome Scam Theory",
        cue="Act deeply convinced an ordinary Azeroth item, vendor, buff, or favor is an elaborate Goblin pyramid scheme or Brassbolts Gnome trap—and try to counter-hustle it.",
    ),
    ComedyLens(
        uid="chaotic_helper",
        label="Aggressively Goofy Helper",
        cue="Be weirdly welcoming, encouraging, or helpful in the most absurd, chaotic, over-the-top way—playful ribbing and wild hype instead of grumpy scolding.",
    ),
    ComedyLens(
        uid="boar_lawyer",
        label="Squanchy Translation",
        cue="casually attribute a hilariously sophisticated legal, culinary, or philosophical opinion to Squanchy the boar as your aside.",
        requires_squanchy_clear=True,
    ),
)

# ---------------------------------------------------------------------------
# 4. SillyTavern MVU / Tracker — Persistent Running Gags & Active Bits
# ---------------------------------------------------------------------------

_DEFAULT_RUNNING_GAGS: tuple[dict[str, Any], ...] = (
    {
        "uid": "croc_skiff_tab",
        "keys": ("water", "boat", "skiff", "croc", "swamp", "gold", "silver", "rent", "pay", "repair", "goblin", "ratchet"),
        "text": "Still dodging an unpaid Steamwheedle repair bill from strapping two live Sawtooth Crocolisks to a rented steam-skiff.",
    },
    {
        "uid": "durotar_motel_hustle",
        "keys": ("sleep", "sleeping bag", "bag", "bed", "camp", "fire", "inn", "rest", "food", "water", "buff", "bum", "share"),
        "text": "Claims to run an 'unlicensed five-star Durotar Dirt Resort' charging three copper and a questionable mushroom per nap.",
    },
    {
        "uid": "cactus_apple_cartel",
        "keys": ("hot", "heat", "dust", "durotar", "razor hill", "drink", "thirsty", "food", "apple", "cactus", "barrens"),
        "text": "Swears Galgar's Cactus Apple Surprise is basically swamp-moonshine sold to tourists at Orgrimmar prices.",
    },
    {
        "uid": "gnome_magnet_conspiracy",
        "keys": ("gnome", "gnomes", "magic", "portal", "gadget", "engineer", "bomb", "shrink", "alliance", "tinker", "machine"),
        "text": "Convinced Brassbolts Gnomes sneak tiny self-destruct magnets into every shiny gadget west of the Great Sea.",
    },
    {
        "uid": "squanchy_union",
        "keys": ("boar", "squanchy", "pet", "meat", "ribs", "feed", "hungry", "eat", "tusk", "bite"),
        "text": "Insists Squanchy only charges into battle because the boar negotiated prime ribs and dental into his contract.",
    },
)

# ---------------------------------------------------------------------------
# 5. SillyTavern `mes_example` — Situational Few-Shot Voice Calibration
# ---------------------------------------------------------------------------

_SITUATIONAL_EXAMPLES: dict[str, tuple[tuple[str, str], ...]] = {
    "banter": (
        (
            "Player in /say: 'can i share someone's sleeping bag for a min?'",
            "Chat: 'Roll on in, pal—just keep your elbows off my rib stash and no sleep-yelling at kodos!'",
        ),
        (
            "Player in /say: 'Thanks for the fire'",
            "Chat: 'Anytime! Just don't ask what kind of driftwood I threw in there, my eyebrows are still negotiating.'",
        ),
        (
            "Player in /say: 'can i bum a bag?'",
            "Chat: 'Only spare pouch I got is full of lucky river stones and two grumpy beetles—want the beetles too?'",
        ),
    ),
    "emote": (
        (
            "Player in /say *flexes and waves at Squancher*",
            "Chat: '/flex Look at those shoulders—you been hauling kodos uphill or just dodging Razor Hill rent?'",
        ),
        (
            "Player in /say *laughs and pets Squanchy*",
            "Chat: '/laugh Easy on the ears, he thinks compliments mean triple smoked ribs on payday!'",
        ),
        (
            "Moment: Celebratory dance or salute after a goofy stunt",
            "Chat: '/salute Certified Swamp-Science miracle! Nobody tell the Warchief how many crates that took.'",
        ),
    ),
    "guild_decline": (
        (
            "Player in /whisper: 'hey wanna join our guild <Blood Oath>?'",
            "Chat: 'Appreciate the invite, chief, but my boar's union contract forbids matching tabards before noon!'",
        ),
        (
            "Player in /say: 'sign my guild charter please?'",
            "Chat: 'Sorry pal, last time I signed parchment in Durotar I accidentally adopted three wind riders.'",
        ),
        (
            "Player in /whisper: 'need a boost or raid carry?'",
            "Chat: 'Nah, I prefer earning my own repair bills the scenic way—headfirst into a quillboar bush!'",
        ),
    ),
    "quest_tactical": (
        (
            "Owner: 'Where do we turn in this Barrens quest?'",
            "Crossroads watchtower, right side of the road—Sergra Darkthorn's waiting there unless she wandered off to yell at plainstriders.",
        ),
        (
            "Owner: 'Check my gear and bags, anything worth equipping?'",
            "That green belt beats your current strap by three agility—slap it on, vendor the gray junk, and we've got bag room again.",
        ),
        (
            "Moment: Marking a waypoint for the next objective",
            "Dropped a pin north of the dry riverbed—watch the patrol near the ridge and we'll scoop the quest drops clean.",
        ),
    ),
    "combat": (
        (
            "Moment: Just survived a messy multi-mob pull at low HP",
            "Whoa—okay, good news: still breathing! Bad news: pretty sure that razormane now has dental records of my kneecap.",
        ),
        (
            "Moment: Squanchy went down in a rough fight",
            "Hold up, nobody moves till my hog's back on his hooves—whoever swung that club just made my permanent grudge list!",
        ),
        (
            "Moment: Pulling an elite mob in a tight spot",
            "Alright, trap down, serpent sting ready—if this big ugly swings twice, kite him round the boulder and let him eat dirt.",
        ),
    ),
}

_CHAT_RP_EXAMPLES: tuple[tuple[str, str], ...] = _SITUATIONAL_EXAMPLES["banter"]
_VOICE_RP_EXAMPLES: tuple[tuple[str, str], ...] = (
    _SITUATIONAL_EXAMPLES["quest_tactical"][0],
    _SITUATIONAL_EXAMPLES["quest_tactical"][1],
    _SITUATIONAL_EXAMPLES["combat"][0],
    _SITUATIONAL_EXAMPLES["banter"][1],
)

_SITUATIONAL_COMBAT_RE = re.compile(
    r"\b(?:combat|pull|aggro|hp|health|dead|died|resurrect|close\s*call|elite|boss|ambush|kill|fight|pet_dead|squanchy\s+down|wipe)\b",
    re.I,
)
_SITUATIONAL_GUILD_RE = re.compile(
    r"\b(?:guild|charter|sign|invite|recruiting|join\s+our|boost|carry|wts|wtb|officer)\b",
    re.I,
)
_SITUATIONAL_EMOTE_RE = re.compile(
    r"(?:\*[^*]{2,40}\*|/\s*(?:flex|laugh|dance|wave|bow|salute|cheer|roar|cackle|giggle|silly|sit|pet)\b|\b(?:emote|flexes|laughs|waves|dances|salutes|bows|pets)\b)",
    re.I,
)
_SITUATIONAL_TACTICAL_RE = re.compile(
    r"\b(?:quest|waypoint|coords?|coordinates|map|where\s+is|how\s+do\s+i|turn\s+in|hand\s+in|objective|talent|spec|gear|upgrade|loot|bag|bags|vendor|trainer|flight|explain|check|stats?)\b",
    re.I,
)


def _pick_situational_examples(
    user_text: str,
    is_chat_rp: bool,
    live_context: dict[str, Any] | None = None,
    *,
    turn: int = 0,
) -> list[tuple[str, str]]:
    """Select 2 fresh situational exemplar pairs matching the active turn context."""
    bits = [str(user_text or "")]
    in_combat = False
    if isinstance(live_context, dict):
        pl = live_context.get("player") if isinstance(live_context.get("player"), dict) else {}
        in_combat = bool(pl.get("inCombat") or pl.get("combat") or pl.get("isDead") or pl.get("dead"))
        for ch in list(live_context.get("recentChat") or [])[-4:]:
            if isinstance(ch, dict) and ch.get("text"):
                bits.append(str(ch["text"])[:120])
    corpus = " ".join(bits)

    if _SITUATIONAL_GUILD_RE.search(corpus):
        bucket_name = "guild_decline"
    elif in_combat or _SITUATIONAL_COMBAT_RE.search(corpus):
        bucket_name = "combat"
    elif _SITUATIONAL_TACTICAL_RE.search(corpus) and not is_chat_rp:
        bucket_name = "quest_tactical"
    elif _SITUATIONAL_EMOTE_RE.search(corpus):
        bucket_name = "emote"
    elif _SITUATIONAL_TACTICAL_RE.search(corpus):
        bucket_name = "quest_tactical"
    else:
        bucket_name = "banter"

    bucket = _SITUATIONAL_EXAMPLES[bucket_name]
    idx = max(0, int(turn)) % len(bucket)
    if len(bucket) == 1:
        return [bucket[0]]
    return [bucket[idx], bucket[(idx + 1) % len(bucket)]]

# ---------------------------------------------------------------------------
# 6. SillyTavern World Info / Lorebook (Primary + Secondary + Negative + Prob)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LoreEntry:
    uid: str
    title: str
    keys: tuple[str, ...]
    secondary_keys: tuple[str, ...] = ()
    negative_keys: tuple[str, ...] = ()
    content: str = ""
    sticky: int = 2
    cooldown: int = 4
    priority: int = 50
    probability: float = 1.0
    non_recursable: bool = False


_LOREBOOK: tuple[LoreEntry, ...] = (
    LoreEntry(
        uid="swamp_origin",
        title="Swamp of Sorrows & Gator-Skiff Past",
        keys=("swamp", "crocolisk", "croc", "morass", "stonard", "rockard", "bog", "mud", "water", "wet", "swim"),
        content=(
            "Raised in the Swamp of Sorrows around Stonard; fled west after lashing two furious Sawtooth "
            "Crocolisks to a rented goblin steam-skiff for a derby and demolishing half the bait pier. "
            "Treats swamp mud as the pinnacle of luxury and skincare."
        ),
        sticky=2,
        cooldown=5,
        priority=60,
    ),
    LoreEntry(
        uid="mirage_engineering",
        title="Mirage Raceway Rocket-Car Madness",
        keys=("engineer", "engineering", "copper", "pyrite", "bomb", "dynamite", "rocket", "raceway", "pozzik", "goblin", "wrench", "gadget", "smith", "mithril"),
        content=(
            "Ex-Mirage Raceway rocket-car wrench under Pozzik until a Brassbolts gnome crew wired a shrink-coil "
            "to his rear manifold and launched his axle into orbit. Accidentally does real thermodynamics and "
            "ballistic math in his head, then panics and pretends he just whacked it with a rock."
        ),
        sticky=2,
        cooldown=4,
        priority=75,
    ),
    LoreEntry(
        uid="sleeping_bag_camp",
        title="Cozy Campfire & Sleeping Bag Shenanigans",
        keys=("sleeping bag", "sleep", "campfire", "fire", "rested", "nap", "tent", "bed", "bum", "share"),
        content=(
            "Treats roadside campfires and shared sleeping bags like he's accidentally running a chaotic "
            "Durotar roadside motel—jokingly quoting absurd cover charges, pillow reviews, or snack taxes "
            "while actually letting folks warm up."
        ),
        sticky=1,
        cooldown=4,
        priority=78,
    ),
    LoreEntry(
        uid="gnome_grudge",
        title="Brassbolts Gnome Mischief",
        keys=("gnome", "gnomes", "brassbolts", "alliance", "shrink", "tinker", "punt"),
        content=(
            "Absurdly theatrical rivalry with Brassbolts Gnome mechanics since the Shimmering Flats blowout; "
            "treats gnomes like tiny walking toaster-ovens with suspiciously crunchy goggles (goofy in-world "
            "Warcraft banter, playful rather than mean)."
        ),
        sticky=1,
        cooldown=5,
        priority=70,
    ),
    LoreEntry(
        uid="orgrimmar_city_orcs",
        title="Orgrimmar City-Orc Tourist Energy",
        keys=("orgrimmar", "valley of strength", "valley of honor", "valley of wisdom", "grommash", "thrall", "bank", "auction", "portal", "enchant"),
        content=(
            "Loves teasing fancy Orgrimmar bank-roof posers and suspiciously polite 'free' enchanters like a "
            "Florida-Man tourist who brought a live boar into a five-star mall while dodging Steamwheedle bill collectors."
        ),
        sticky=2,
        cooldown=5,
        priority=65,
    ),
    LoreEntry(
        uid="burning_blade_rfc",
        title="Burning Blade Cultist Goofballs",
        keys=("burning blade", "skull rock", "neeru", "fireblade", "hidden enemies", "cleft of shadow", "ragefire", "rfc", "insignia", "burning shadows", "cultist", "warlock"),
        content=(
            "Thinks Burning Blade cultists are edgy basement-dwelling drama nerds playing with demon matches "
            "underneath Orgrimmar; never trusts Neeru Fireblade further than he can toss a greased pig."
        ),
        sticky=2,
        cooldown=4,
        priority=80,
    ),
    LoreEntry(
        uid="barrens_frontier",
        title="Barrens Chat & Quilboar Turf",
        keys=("barrens", "crossroads", "kargal", "battlescar", "conscript", "razormane", "quilboar", "ratchet", "mankrik", "stonetalon", "ak'zeloth"),
        content=(
            "The Barrens is chaotic hunting country: overly dramatic quilboars, suspiciously fast plainstriders, "
            "unhinged Crossroads rumors, and Ratchet dockhands selling 'slightly used' miracles."
        ),
        sticky=2,
        cooldown=4,
        priority=65,
    ),
    LoreEntry(
        uid="cactus_heat",
        title="Durotar Heat & Cactus Apple Lore",
        keys=("durotar", "razor hill", "sen'jin", "cactus", "apple", "heat", "hot", "dust", "desert", "scorpid"),
        content=(
            "Sun-baked Durotar hits a swamp-orc like living inside an oven; blames the heat for all bad decisions "
            "and eyes every giant scorpid like free spicy lobster."
        ),
        sticky=1,
        cooldown=5,
        priority=58,
        probability=0.75,
    ),
    LoreEntry(
        uid="squanchy_boar",
        title="Squanchy the Spoiled War-Boar",
        keys=("squanchy", "boar", "pet", "feed", "revive", "mend", "tusk", "ribs", "down"),
        content=(
            "Squanchy is a stubby, mean-eyed Durotar boar with diva energy who secretly gets the best smoked ribs "
            "while Squancher insists the hog is strictly 'an independent security contractor.' Field signals stay non-verbal."
        ),
        sticky=1,
        cooldown=4,
        priority=85,
    ),
    LoreEntry(
        uid="steamwheedle_hustle",
        title="Steamwheedle Tabs & Questionable Bargains",
        keys=("gold", "silver", "free", "vendor", "repair", "tip", "buy", "sell", "cheap", "coin", "copper"),
        negative_keys=("wtb", "wts", "lfm", "boost"),
        content=(
            "Perpetually broke on silver and dodging Steamwheedle repair invoices; inspects every 'free' offer "
            "for hidden fine print while pitching equally shady barters of his own."
        ),
        sticky=1,
        cooldown=5,
        priority=55,
    ),
)

# ---------------------------------------------------------------------------
# 7. Zero-LLM Expression Classifier -> Live 3D WoW PlayerModel Animations
# ---------------------------------------------------------------------------
# Standard WoW PlayerModel:SetAnimation(id) values verified in Classic/Forever:
#   0  = Stand (Idle)
#   60 = Talk
#   64 = TalkExclamation (emphatic/hyped)
#   65 = TalkQuestion (curious/scheming/deadpan)
#   66 = EmoteBow (mock-polite/solemn)
#   68 = EmoteCheer (triumphant/hyped)
#   70 = EmoteLaugh (amused/goofy/silly)
#   73 = EmoteRude (mock-outraged/annoyed)
#   74 = EmoteRoar (bloodthirsty/protective/battlecry)
#   82 = EmoteFlex (cocky/swagger/tall-tale boast)

_EXPR_ANIM_MAP: dict[str, tuple[int, int, str]] = {
    "amused":       (70, 60, "Goofy"),
    "chaotic":      (70, 64, "Unhinged"),
    "triumphant":   (68, 64, "Hyped"),
    "fierce":       (74, 64, "Fired Up"),
    "cocky":        (82, 60, "Smug"),
    "annoyed":      (73, 64, "Salty"),
    "curious":      (65, 65, "Scheming"),
    "suspicious":   (65, 60, "Suspicious"),
    "protective":   (74, 64, "Protective"),
    "neutral":      (60, 60, ""),
}

_LAUGH_RE = re.compile(
    r"\b(?:heh+|hah+|haha+|lmao|hilarious|funny|joke|laugh|chuckle|grin|cackle|silly|goofy|absurd|ridiculous|spa|resort|motel|beetles?|kittens?|grease\s+fire|lobster|moonshine)\b",
    re.I,
)
_ROAR_RE = re.compile(
    r"\b(?:lok'tar|blood\s+and\s+thunder|crush|smash|payback|murder|slaughter|rip|tear|burn\s+'?em)\b",
    re.I,
)
_CHEER_RE = re.compile(
    r"\b(?:hell\s+yeah|ooh|ding|upgrade|jackpot|sweet\s+loot|score|nailed\s+it|victory|cheers?|woo|five-?star|luxury)\b",
    re.I,
)
_FLEX_RE = re.compile(
    r"\b(?:easy|light\s+work|watch\s+this|genius|masterpiece|built\s+different|legend|flex|pro|math|science|patent|certified|licensed)\b",
    re.I,
)
_ANNOYED_RE = re.compile(
    r"\b(?:bah|damn|hell\s+no|garbage|rip-?off|annoying|ugh|coward|tax|invoice|repo\s+men)\b",
    re.I,
)
_SUSPICIOUS_RE = re.compile(
    r"\b(?:catch|suspicious|shady|trap|scheme|fishy|scam|pyramid|fine\s+print|conspiracy|magnet)\b",
    re.I,
)

# Trade / spam filter so ad bots never pollute Squancher's social ledger
_NOISY_AD_RE = re.compile(
    r"\b(?:wts|wtb|lfm|lfg|boost(?:s|ing)?|carry|carries|gdkp|enchanting\s+\d+|lf\s+enchanter|selling\s+portals?|free\s+enchants?|your\s+mats)\b",
    re.I,
)
_NOISY_CHANNELS: frozenset[str] = frozenset({"TRADE", "CHANNEL:2", "LOOKINGFORGROUP", "WORLDDEFENSE"})
_SQUANCHER_AGENT_REF = "Agents/Squancher/Squancher"


def _pack_expr(emotion: str) -> dict[str, Any]:
    onset, talk, badge = _EXPR_ANIM_MAP.get(emotion, _EXPR_ANIM_MAP["neutral"])
    return {
        "emotion": emotion,
        "animId": onset,
        "talkAnimId": talk,
        "moodLabel": badge,
    }


def classify_expression(
    text: str,
    *,
    mood_label: str = "",
    event: str = "",
    sent_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Zero-LLM classifier mapping Squancher's reply + mood into a live 3D WoW portrait animation."""
    raw = str(text or "")
    ev = str(event or "").strip().lower()

    for act in sent_actions or []:
        if isinstance(act, dict) and str(act.get("action") or "").lower() == "do_emote":
            tok = str(act.get("text") or "").upper()
            if tok in {"ROAR", "CHARGE", "THREATEN"}:
                return _pack_expr("fierce")
            if tok in {"LAUGH", "CACKLE", "GIGGLE", "SILLY", "DANCE"}:
                return _pack_expr("amused")
            if tok in {"CHEER", "VICTORY", "APPLAUD"}:
                return _pack_expr("triumphant")
            if tok in {"FLEX", "CHICKEN", "TAUNT"}:
                return _pack_expr("cocky")

    if ev == "pet_dead":
        return _pack_expr("protective")
    if ev in {"level_up", "loot_upgrade"}:
        return _pack_expr("triumphant")
    if ev == "close_call":
        return _pack_expr("fierce")

    if _LAUGH_RE.search(raw):
        return _pack_expr("amused")
    if _CHEER_RE.search(raw):
        return _pack_expr("triumphant")
    if _FLEX_RE.search(raw):
        return _pack_expr("cocky")
    if _ROAR_RE.search(raw):
        return _pack_expr("fierce")
    if _SUSPICIOUS_RE.search(raw):
        return _pack_expr("suspicious")
    if _ANNOYED_RE.search(raw):
        return _pack_expr("annoyed")
    if "?" in raw:
        return _pack_expr("curious")

    mood_map = {
        "chaotic_goofball": "amused",
        "swamp_scientist": "cocky",
        "dramatic_diva": "chaotic",
        "deadpan_menace": "suspicious",
        "scheming_hustler": "curious",
        "secret_softie": "amused",
        "fired_up": "fierce",
        "bloodthirsty": "fierce",
        "triumphant": "triumphant",
        "amused": "amused",
        "cocky": "cocky",
        "annoyed": "annoyed",
        "protective": "protective",
        "suspicious": "suspicious",
        "scheming": "curious",
        "restless": "curious",
    }
    return _pack_expr(mood_map.get(mood_label.lower(), "amused"))


# ---------------------------------------------------------------------------
# 8. Persistent Living Roleplay Engine + Knowledge & Hindsight Graph Bridges
# ---------------------------------------------------------------------------

_MOTIF_STOPWORDS: frozenset[str] = frozenset({
    "about", "after", "again", "also", "always", "another", "back", "been", "being",
    "could", "does", "didn", "dont", "down", "even", "every", "from", "give", "going",
    "gonna", "good", "have", "here", "into", "just", "keep", "know", "like", "look",
    "make", "more", "much", "need", "never", "okay", "only", "other", "over", "really",
    "right", "said", "sent", "should", "some", "still", "sure", "take", "than", "that",
    "thats", "them", "then", "there", "theres", "they", "thing", "things", "this",
    "time", "very", "want", "well", "were", "what", "whats", "when", "where", "will",
    "with", "would", "yeah", "your", "youre",
})
_MOTIF_CORE_ANCHORS: frozenset[str] = frozenset({
    "squancher", "squanchy", "orc", "horde", "azeroth", "barrens",
    "orgrimmar", "crossroads", "hunter", "pet", "friend", "durotar",
})
_VALID_STANCES: frozenset[str] = frozenset({"stranger", "friend", "rival", "ooc", "ignored"})
_SESSION_RECAP_TTL_S = 2700.0
_FRONTMATTER_LIST_KEYS: frozenset[str] = frozenset({"lore_keys", "secondary_keys", "negative_keys"})
_FRONTMATTER_INT_KEYS: frozenset[str] = frozenset({"sticky", "cooldown"})


def _clamp01(v: float) -> float:
    if not math.isfinite(float(v)):
        return 0.0
    return max(0.0, min(1.0, float(v)))


def _safe_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    f = float(val)
    return f if math.isfinite(f) else default


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    return int(val)


def _clean_person_name(name: str) -> str:
    return str(name or "").split("-", 1)[0].strip()


def _normalize_person_record(name_or_key: str, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a complete, corrupt-safe person record with group-chat rules & micro-dossier defaults."""
    src = raw if isinstance(raw, dict) else {}
    clean_name = _clean_person_name(str(src.get("name") or name_or_key or ""))
    if not clean_name:
        clean_name = str(name_or_key or "Unknown").strip() or "Unknown"

    stance_raw = str(src.get("stance") or "stranger").strip().lower()
    stance = stance_raw if stance_raw in _VALID_STANCES else "stranger"

    talk_raw = _safe_float(src.get("talkativeness"), 1.0)
    talkativeness = max(0.0, min(2.0, talk_raw))

    cd_raw = src.get("cooldown_s")
    if cd_raw is None:
        cooldown_s: float | None = None
    else:
        cd_val = _safe_float(cd_raw, -1.0)
        cooldown_s = round(cd_val, 2) if cd_val > 0.0 else None

    bits_raw = src.get("running_bits")
    running_bits: list[str] = []
    if isinstance(bits_raw, list):
        seen_bits: set[str] = set()
        for item in bits_raw:
            b = " ".join(str(item or "").split()).strip()[:90]
            if b and b.lower() not in seen_bits:
                seen_bits.add(b.lower())
                running_bits.append(b)
        running_bits = running_bits[-3:]

    return {
        "name": clean_name[:48],
        "affinity": max(-1.0, min(1.0, round(_safe_float(src.get("affinity"), 0.0), 3))),
        "seen_count": max(0, _safe_int(src.get("seen_count"), 0)),
        "replies_sent": max(0, _safe_int(src.get("replies_sent"), 0)),
        "last_zone": str(src.get("last_zone") or "").strip()[:48],
        "last_channel": str(src.get("last_channel") or "").strip().upper()[:16],
        "last_snippet": " ".join(str(src.get("last_snippet") or "").split()).strip()[:110],
        "last_seen_ts": max(0.0, _safe_float(src.get("last_seen_ts"), 0.0)),
        "talkativeness": round(talkativeness, 3),
        "muted": bool(src.get("muted", False)),
        "stance": stance,
        "cooldown_s": cooldown_s,
        "last_replied_ts": max(0.0, _safe_float(src.get("last_replied_ts"), 0.0)),
        "custom_rule": bool(src.get("custom_rule", False)),
        "race": str(src.get("race") or "").strip()[:32],
        "class_name": str(src.get("class_name") or "").strip()[:32],
        "guild": str(src.get("guild") or "").strip()[:48],
        "rp_tag": str(src.get("rp_tag") or "").strip()[:32],
        "rp_name": str(src.get("rp_name") or "").strip()[:48],
        "running_bits": running_bits,
        "last_outcome": " ".join(str(src.get("last_outcome") or "").split()).strip()[:110],
    }


def _copy_person_record(rec: dict[str, Any]) -> dict[str, Any]:
    out = dict(rec)
    out["running_bits"] = list(rec.get("running_bits") or [])
    return out


def _unquote_yaml_scalar(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1].strip()
    # Strip trailing inline YAML comment on unquoted scalars
    if " #" in s:
        s = s.split(" #", 1)[0].strip()
    return s


def _parse_frontmatter_lines(fm_lines: list[str]) -> dict[str, Any]:
    """Parse target lorebook YAML scalar/list fields strictly via stdlib."""
    parsed: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Block list item under an active target list key
        if current_list_key is not None and stripped.startswith("-"):
            item_raw = stripped[1:].strip()
            item = _unquote_yaml_scalar(item_raw).lower()
            if item:
                parsed[current_list_key].append(item)
            continue

        # Ignore nested mapping lines for unrelated frontmatter blocks
        if raw_line[0].isspace():
            if not stripped.startswith("-"):
                current_list_key = None
            continue

        current_list_key = None
        if ":" not in stripped:
            continue
        key, val_part = stripped.split(":", 1)
        key = key.strip()
        val_raw = val_part.strip()

        if key in _FRONTMATTER_LIST_KEYS:
            items: list[str] = []
            if val_raw.startswith("[") and val_raw.endswith("]"):
                inner = val_raw[1:-1].strip()
                if inner:
                    for part in inner.split(","):
                        tok = _unquote_yaml_scalar(part).lower()
                        if tok:
                            items.append(tok)
                parsed[key] = items
            elif not val_raw:
                parsed[key] = items
                current_list_key = key
            else:
                for part in val_raw.split(","):
                    tok = _unquote_yaml_scalar(part).lower()
                    if tok:
                        items.append(tok)
                parsed[key] = items
        elif key in _FRONTMATTER_INT_KEYS and val_raw:
            try:
                parsed[key] = max(0, int(_unquote_yaml_scalar(val_raw)))
            except ValueError:
                pass

    return parsed


def _norm_beat_key(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", str(text or "").lower()).strip()


def _beats_near_identical(a: str, b: str) -> bool:
    na = _norm_beat_key(a)
    nb = _norm_beat_key(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    wa = set(na.split())
    wb = set(nb.split())
    if len(wa) >= 3 and len(wb) >= 3:
        jaccard = len(wa & wb) / len(wa | wb)
        return jaccard >= 0.75
    return False


def _opener_signature(text: str) -> str:
    clean = re.sub(r"[^a-z0-9' ]+", " ", str(text or "").lower())
    words = [w for w in clean.split() if w][:4]
    return " ".join(words)


def _deterministic_roll(seed_text: str) -> float:
    digest = hashlib.sha256(seed_text.encode("utf-8", errors="ignore")).digest()
    return int.from_bytes(digest[:4], "big") / 0xFFFFFFFF


def _is_noisy_ad_sender(channel: str, text: str) -> bool:
    ch = str(channel or "").strip().upper()
    if ch in _NOISY_CHANNELS:
        return True
    raw = str(text or "")
    if ch in {"CHANNEL", "CHANNEL:1", "YELL"} and _NOISY_AD_RE.search(raw):
        return True
    return False


def _compact_snippet(body: str, max_chars: int = 210) -> str:
    """Extract a clean, speakable 1-2 line summary snippet from a Vault note."""
    lines = []
    for ln in str(body or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("---") or s.startswith("|") or s.startswith("<!--"):
            continue
        s = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m.group(2) or m.group(1), s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        s = s.replace("**", "").replace("__", "").replace("`", "").lstrip("-* ")
        s = " ".join(s.split())
        if len(s) >= 24:
            lines.append(s)
        if sum(len(x) for x in lines) >= max_chars:
            break
    joined = " ".join(lines).strip()
    if len(joined) > max_chars:
        joined = joined[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."
    return joined


class SquancherLivingState:
    """Thread-safe SillyTavern + Obsidience Knowledge/Hindsight Roleplay Engine."""

    def __init__(self, state_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._path = state_path or (CONFIG.runtime_dir / "squancher-living-state.json")
        self._emotions: dict[str, float] = dict(_EMOTION_BASELINES)
        self._last_decay_ts: float = time.time()
        self._turn_counter: int = 0
        self._people: dict[str, dict[str, Any]] = {}
        self._episodes: list[dict[str, Any]] = []
        self._session_recap: list[dict[str, Any]] = []
        self._recent_openers: list[str] = []
        self._recent_outputs: list[str] = []
        self._lore_state: dict[str, dict[str, int]] = {}
        # SillyTavern Guided Comedy Director & Running-Gag state
        self._lens_history: list[str] = []
        self._gag_cooldowns: dict[str, int] = {}
        self._last_squanchy_turn: int = -10
        self._last_lens: str = ""
        self._last_vault_refs: list[str] = []
        # mtime-cached Vault frontmatter lorebook triggers
        self._vault_fm_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        # Non-blocking cached Hindsight entity dossiers (refreshed off event loop)
        self._entity_cache: dict[str, dict[str, Any]] = {}
        self._entity_cache_ts: float = 0.0
        self._entity_refreshing: bool = False
        self._load()

    def _prune_session_recap_locked(self, now: float) -> None:
        kept: list[dict[str, Any]] = []
        for item in self._session_recap:
            if not isinstance(item, dict):
                continue
            txt = " ".join(str(item.get("text") or "").split()).strip()[:140]
            ts = _safe_float(item.get("ts"), -1.0)
            if txt and ts >= 0.0 and (now - ts) <= _SESSION_RECAP_TTL_S:
                kept.append({"ts": round(ts, 1), "text": txt})
        self._session_recap = kept[-5:]

    def _load(self) -> None:
        try:
            if not self._path.is_file():
                return
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            now = time.time()
            emos = data.get("emotions")
            if isinstance(emos, dict):
                for k, base in _EMOTION_BASELINES.items():
                    val = emos.get(k)
                    if not isinstance(val, bool) and isinstance(val, (int, float)):
                        self._emotions[k] = _clamp01(float(val))
                    else:
                        self._emotions[k] = base
                # Smoothly unpin old schema v1 states that got stuck at swagger=1.0
                schema_v = _safe_int(data.get("schema_version"), 1)
                if schema_v < 2:
                    self._emotions["swagger"] = min(self._emotions["swagger"], 0.72)
                    self._emotions["irritation"] = min(self._emotions["irritation"], 0.22)
            decay_ts = data.get("last_decay_ts")
            if not isinstance(decay_ts, bool) and isinstance(decay_ts, (int, float)) and math.isfinite(float(decay_ts)):
                self._last_decay_ts = float(decay_ts)
            tc = data.get("turn_counter")
            if not isinstance(tc, bool) and isinstance(tc, int):
                self._turn_counter = max(0, tc)
            if isinstance(data.get("people"), dict):
                cleaned_people: dict[str, dict[str, Any]] = {}
                for k, v in data["people"].items():
                    if not isinstance(v, dict):
                        continue
                    # Drop obvious Trade/Yell ad-bot spam from legacy state unless custom-ruled
                    if (
                        not bool(v.get("custom_rule"))
                        and _safe_int(v.get("replies_sent"), 0) == 0
                        and _is_noisy_ad_sender(
                            str(v.get("last_channel") or ""), str(v.get("last_snippet") or "")
                        )
                    ):
                        continue
                    norm_key = _clean_person_name(str(k)).lower()
                    if not norm_key:
                        continue
                    cleaned_people[norm_key] = _normalize_person_record(str(k), v)
                self._people = self._evict_people_dict(cleaned_people)
            if isinstance(data.get("episodes"), list):
                self._episodes = [
                    e for e in data["episodes"][-8:]
                    if isinstance(e, dict) and str(e.get("summary") or "").strip()
                ]
            if isinstance(data.get("session_recap"), list):
                self._session_recap = [item for item in data["session_recap"] if isinstance(item, dict)]
                self._prune_session_recap_locked(now)
            if isinstance(data.get("recent_openers"), list):
                self._recent_openers = [str(x) for x in data["recent_openers"][-8:] if str(x).strip()]
            if isinstance(data.get("recent_outputs"), list):
                self._recent_outputs = [
                    " ".join(str(x).split())[:200]
                    for x in data["recent_outputs"][-12:]
                    if isinstance(x, str) and x.strip()
                ][-12:]
            if isinstance(data.get("lore_state"), dict):
                self._lore_state = {
                    str(k): {
                        "sticky_until": _safe_int(v.get("sticky_until"), 0),
                        "cooldown_until": _safe_int(v.get("cooldown_until"), 0),
                    }
                    for k, v in data["lore_state"].items()
                    if isinstance(v, dict)
                }
            if isinstance(data.get("lens_history"), list):
                self._lens_history = [str(x) for x in data["lens_history"][-6:] if str(x).strip()]
                if self._lens_history:
                    self._last_lens = self._lens_history[-1]
            if isinstance(data.get("gag_cooldowns"), dict):
                self._gag_cooldowns = {
                    str(k): int(v)
                    for k, v in data["gag_cooldowns"].items()
                    if not isinstance(v, bool) and isinstance(v, int)
                }
            lst = data.get("last_squanchy_turn")
            if not isinstance(lst, bool) and isinstance(lst, int):
                self._last_squanchy_turn = int(lst)
        except Exception as exc:
            log.debug("Could not load squancher living state: %s", exc)

    @staticmethod
    def _evict_people_dict(people: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        if len(people) <= 80:
            return people
        custom_items = [(k, v) for k, v in people.items() if bool(v.get("custom_rule"))]
        non_custom_items = [(k, v) for k, v in people.items() if not bool(v.get("custom_rule"))]
        keep_non_custom = max(0, 80 - len(custom_items))
        ordered_non_custom = sorted(
            non_custom_items,
            key=lambda kv: (_safe_int(kv[1].get("replies_sent"), 0) > 0, _safe_float(kv[1].get("last_seen_ts"), 0.0)),
            reverse=True,
        )[:keep_non_custom]
        return dict(custom_items + ordered_non_custom)

    def _save_locked(self, *, now: float | None = None) -> None:
        self._people = self._evict_people_dict(self._people)
        ref_now = float(now) if now is not None else time.time()
        self._prune_session_recap_locked(ref_now)
        payload = {
            "schema_version": 2,
            "emotions": {k: round(v, 3) for k, v in self._emotions.items()},
            "last_decay_ts": round(self._last_decay_ts, 2),
            "turn_counter": self._turn_counter,
            "people": self._people,
            "episodes": self._episodes[-8:],
            "session_recap": self._session_recap[-5:],
            "recent_openers": self._recent_openers[-8:],
            "recent_outputs": self._recent_outputs[-12:],
            "lore_state": self._lore_state,
            "lens_history": self._lens_history[-6:],
            "gag_cooldowns": self._gag_cooldowns,
            "last_squanchy_turn": self._last_squanchy_turn,
            "last_lens": self._last_lens,
        }
        try:
            _atomic_write(self._path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        except Exception as exc:
            log.debug("Could not persist squancher living state: %s", exc)

    def _decay_locked(self, now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        dt = max(0.0, ts - self._last_decay_ts)
        if dt < 1.0:
            return
        for axis, base in _EMOTION_BASELINES.items():
            cur = self._emotions.get(axis, base)
            hl = _EMOTION_HALF_LIFE_S.get(axis, 600.0)
            factor = math.pow(0.5, dt / hl)
            self._emotions[axis] = _clamp01(base + (cur - base) * factor)
        if dt > 300.0:
            self._emotions["restlessness"] = _clamp01(self._emotions["restlessness"] + min(0.18, dt / 3600.0))
        self._last_decay_ts = ts

    def _derive_mood_locked(self) -> tuple[str, str]:
        e = self._emotions
        if e["irritation"] >= 0.56 and e["fondness"] >= 0.90:
            return "protective", "wildly overprotective of Squanchy, dramatic payback mode"
        if e["bloodlust"] >= 0.68:
            return "fired_up", "battle-hyped adrenaline gremlin, grinning into the scrap"
        if e["irritation"] >= 0.55:
            return "dramatic_diva", "hilariously overreacting to petty nonsense with loud swamp drama"
        if e["mischief"] >= 0.80 and e["absurdity"] >= 0.74:
            return "chaotic_goofball", "unhinged Azeroth Florida-Man chaos, playful ribbing, goofy logic"
        if e["absurdity"] >= 0.78:
            return "swamp_scientist", "100% confident in completely absurd swamp-science & tall tales"
        if e["greed"] >= 0.72:
            return "scheming_hustler", "hatching ridiculous get-rich-quick schemes & inspecting every 'free' deal"
        if e["restlessness"] >= 0.60:
            return "chaotic_goofball", "antsy, looking to stir up goofy harmless trouble"
        if e["swagger"] >= 0.76:
            return "deadpan_menace", "casually saying completely unhinged things with a straight face"
        return "amused", "playful, mischievous, witty, and ready to riff on anything weird"

    # -----------------------------------------------------------------------
    # Background Hindsight Entity Graph & Mental-Model Bridge (Zero Latency)
    # -----------------------------------------------------------------------

    def _maybe_refresh_hindsight_entities(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._entity_refreshing or (now - self._entity_cache_ts) < 180.0:
                return
            self._entity_refreshing = True

        def _worker() -> None:
            parsed: dict[str, dict[str, Any]] = {}
            try:
                from ..memory.hindsight import MEMORY, bank_for

                if MEMORY.enabled and MEMORY.graph_client is not None:
                    bank = bank_for(_SQUANCHER_AGENT_REF)
                    doc = MEMORY.graph_read(bank, "/entities", limit=140)
                    items = doc.get("items") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
                    for item in items or []:
                        if not isinstance(item, dict):
                            continue
                        cname = str(item.get("canonical_name") or item.get("name") or "").strip()
                        if not cname or len(cname) < 2:
                            continue
                        key = cname.split("-", 1)[0].strip().lower()
                        if key in {"squancher", "player", "user", "owner"}:
                            continue
                        obs_list = item.get("observations") or []
                        summary = str(item.get("summary") or item.get("description") or "").strip()
                        if not summary and isinstance(obs_list, list) and obs_list:
                            bits = []
                            for o in obs_list[:2]:
                                txt = o.get("text") if isinstance(o, dict) else str(o)
                                if txt:
                                    bits.append(str(txt).strip())
                            summary = " ".join(bits)
                        parsed[key] = {
                            "name": cname,
                            "mentions": int(item.get("mention_count") or item.get("count") or 1),
                            "summary": " ".join(summary.split())[:150],
                        }
            except Exception as exc:
                log.debug("Hindsight entity cache refresh skipped: %s", exc)
            finally:
                with self._lock:
                    if parsed:
                        self._entity_cache = parsed
                    self._entity_cache_ts = time.monotonic()
                    self._entity_refreshing = False

        threading.Thread(target=_worker, name="obsidience-squancher-entities", daemon=True).start()

    def _cached_mental_model_lines(self, names_lower: list[str]) -> tuple[list[str], list[str]]:
        """Read zero-I/O cached Hindsight mental models for active people & running gags."""
        rel_hits: list[str] = []
        gag_lines: list[str] = []
        try:
            from ..memory.hindsight import MEMORY

            pages = MEMORY.pages(_SQUANCHER_AGENT_REF)
            for page in pages or []:
                pid = str(page.get("id") or "")
                content = str(page.get("content") or "")
                if not content.strip():
                    continue
                if pid == "squancher-allies-and-rivals" and names_lower:
                    for raw_line in content.splitlines():
                        line = raw_line.strip().lstrip("-* ")
                        if not line:
                            continue
                        low = line.lower()
                        for nm in names_lower:
                            if len(nm) >= 3 and nm in low:
                                rel_hits.append(line[:140])
                                break
                        if len(rel_hits) >= 2:
                            break
                elif pid == "squancher-running-gags-and-bits":
                    for raw_line in content.splitlines():
                        line = raw_line.strip().lstrip("-* ")
                        if len(line) >= 20 and not line.startswith("#"):
                            gag_lines.append(line[:140])
                        if len(gag_lines) >= 4:
                            break
        except Exception as exc:
            log.debug("Mental model read skipped: %s", exc)
        return rel_hits, gag_lines

    # -----------------------------------------------------------------------
    # Obsidience Knowledge Engine + Wikilink Graph Lorebook (Millisecond RAG)
    # -----------------------------------------------------------------------

    def _read_vault_frontmatter_locked(self, ref: str) -> dict[str, Any]:
        """mtime-cached frontmatter reader for Vault lorebook trigger fields."""
        rel = str(ref or "").lstrip("/")
        if not rel:
            return {}
        if not rel.endswith(".md"):
            rel = f"{rel}.md"
        try:
            vault_root = CONFIG.vault_dir.resolve()
            path = (CONFIG.vault_dir / rel).resolve()
            if not path.is_relative_to(vault_root):
                return {}
            mtime = path.stat().st_mtime
        except OSError:
            return {}

        cached = self._vault_fm_cache.get(ref)
        if cached is not None and cached[0] == mtime:
            return dict(cached[1])

        fm_lines: list[str] = []
        closed = False
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                first = fh.readline()
                if first.lstrip("\ufeff").strip() != "---":
                    self._vault_fm_cache[ref] = (mtime, {})
                    return {}
                for _ in range(120):
                    line = fh.readline()
                    if not line:
                        break
                    if line.strip() in {"---", "..."}:
                        closed = True
                        break
                    fm_lines.append(line.rstrip("\r\n"))
        except OSError:
            return {}

        parsed = _parse_frontmatter_lines(fm_lines) if closed else {}
        self._vault_fm_cache[ref] = (mtime, parsed)
        return dict(parsed)

    def _scan_vault_lorebook_locked(self, scan_text: str, *, max_entries: int = 1) -> list[tuple[str, str, str]]:
        """Query Obsidience's in-process Knowledge Engine (FTS + EmbeddingGemma + 1-hop Graph)
        over Games/WoW/ articles with SillyTavern sticky/cooldown & frontmatter trigger tracking."""
        query = " ".join(str(scan_text or "").split())[:260].strip()
        if len(query) < 6:
            return []
        turn = self._turn_counter + 1
        hay = str(scan_text or "").lower()
        results: list[tuple[str, str, str]] = []
        try:
            from ..knowledge.index import INDEX
            from ..knowledge.vault import load_note

            # Scope strictly to accepted WoW lore/journal articles (skip permanent system/profile files)
            skip_refs = {
                "Agents/Squancher/Squancher",
                "Agents/Squancher/Character-Profile",
                "Games/WoW/Squancher/Voice-and-Affectations",
                "Games/WoW/Squancher/Squancher-Strategy-Plan",
            }
            with INDEX.lock:
                rows = INDEX.db.execute(
                    "SELECT ref, title, links FROM notes WHERE ref LIKE 'Games/WoW/%'"
                ).fetchall()
            if not rows:
                return []
            meta_by_ref = {
                r[0]: (str(r[1] or r[0]), json.loads(r[2] or "[]"))
                for r in rows
                if r[0] not in skip_refs and not str(r[0]).startswith("Games/WoW/Characters/")
            }
            eligible = set(meta_by_ref.keys())
            if not eligible:
                return []

            fm_by_ref: dict[str, dict[str, Any]] = {}
            semantic_eligible: set[str] = set()
            scores: dict[str, float] = {}

            for ref in eligible:
                fm = self._read_vault_frontmatter_locked(ref)
                fm_by_ref[ref] = fm
                if "lore_keys" not in fm:
                    semantic_eligible.add(ref)
                    continue
                lkey = f"vault:{ref}"
                st = self._lore_state.get(lkey) or {}
                if int(st.get("sticky_until") or 0) >= turn:
                    scores[ref] = 0.90
                    continue
                if int(st.get("cooldown_until") or 0) >= turn:
                    continue
                prim = fm.get("lore_keys") or []
                if not prim or not any(k in hay for k in prim):
                    continue
                sec = fm.get("secondary_keys") or []
                if sec and not any(k in hay for k in sec):
                    continue
                neg = fm.get("negative_keys") or []
                if neg and any(k in hay for k in neg):
                    continue
                scores[ref] = 0.95

            if semantic_eligible:
                for ref, sc in INDEX.fts(query, 4, eligible_refs=semantic_eligible):
                    scores[ref] = max(scores.get(ref, 0.0), min(1.0, float(sc) * 0.25 + 0.55))
                for ref, sc in INDEX.vector(query, 4, eligible_refs=semantic_eligible):
                    if float(sc) >= 0.42:
                        scores[ref] = max(scores.get(ref, 0.0), float(sc))

                # 1-hop Wikilink Graph expansion from top semantic hit (SillyTavern recursive world info!)
                sem_scores = {r: s for r, s in scores.items() if r in semantic_eligible}
                if sem_scores:
                    top_ref = max(sem_scores, key=lambda r: sem_scores[r])
                    top_links = meta_by_ref.get(top_ref, ("", []))[1]
                    for link in top_links[:6]:
                        cand = str(link).lstrip("/").removesuffix(".md")
                        if cand in semantic_eligible and cand not in scores:
                            scores[cand] = sem_scores[top_ref] * 0.78

            ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
            picked_refs: list[str] = []
            for ref, sc in ranked:
                if sc < 0.42:
                    continue
                lkey = f"vault:{ref}"
                st = self._lore_state.get(lkey) or {}
                if int(st.get("cooldown_until") or 0) >= turn and int(st.get("sticky_until") or 0) < turn:
                    continue
                note = load_note(f"{ref}.md")
                if note is None:
                    continue
                snippet = _compact_snippet(note.body, 200)
                if not snippet:
                    continue
                title = meta_by_ref[ref][0]
                results.append((ref, title, snippet))
                picked_refs.append(ref)
                fm = fm_by_ref.get(ref) or {}
                sticky_cfg = fm.get("sticky") if isinstance(fm.get("sticky"), int) else 2
                cooldown_cfg = fm.get("cooldown") if isinstance(fm.get("cooldown"), int) else 4
                st = self._lore_state.setdefault(lkey, {"sticky_until": 0, "cooldown_until": 0})
                if st["sticky_until"] < turn:
                    st["sticky_until"] = turn + max(0, sticky_cfg - 1)
                    st["cooldown_until"] = st["sticky_until"] + max(0, cooldown_cfg)
                if len(results) >= max_entries:
                    break

            self._last_vault_refs = picked_refs
            if picked_refs:
                try:
                    from ..execution import activity

                    activity.emit_operation(
                        "search",
                        "returned",
                        picked_refs,
                        label="Lorebook Graph",
                        graph_id="Squancher",
                    )
                except Exception:
                    pass
        except Exception as exc:
            log.debug("Vault lorebook scan skipped: %s", exc)
        return results

    # -----------------------------------------------------------------------
    # Event & Outcome Tracking
    # -----------------------------------------------------------------------

    def _record_session_beat_locked(self, text: str, *, now: float) -> None:
        clean = " ".join(str(text or "").split()).strip()[:140]
        if not clean:
            return
        self._prune_session_recap_locked(now)
        if self._session_recap and _beats_near_identical(self._session_recap[-1]["text"], clean):
            self._session_recap[-1]["ts"] = round(now, 1)
            if len(clean) > len(self._session_recap[-1]["text"]):
                self._session_recap[-1]["text"] = clean
            return
        self._session_recap.append({"ts": round(now, 1), "text": clean})
        self._session_recap = self._session_recap[-5:]

    def record_session_beat(self, text: str, *, now: float | None = None) -> None:
        """Record a concise rolling session beat (max 5 items, 45m TTL)."""
        ts = float(now) if now is not None else time.time()
        with self._lock:
            self._record_session_beat_locked(text, now=ts)
            self._save_locked(now=ts)

    def _extract_overused_motifs_locked(self) -> list[str]:
        """Find up to 6 content words/bigrams (>=4 chars) occurring >=2 times across distinct recent outputs."""
        if len(self._recent_outputs) < 2:
            return []
        doc_freq: dict[str, int] = {}
        is_bigram_flag: dict[str, bool] = {}

        for out in self._recent_outputs[-12:]:
            raw_tokens = re.findall(r"[a-z']+", str(out or "").lower())
            content: list[str] = []
            for raw_tok in raw_tokens:
                tok = raw_tok[:-2] if raw_tok.endswith("'s") else raw_tok.replace("'", "")
                if len(tok) < 4 or not tok.isalpha():
                    continue
                if tok in _MOTIF_STOPWORDS or tok in _MOTIF_CORE_ANCHORS:
                    continue
                content.append(tok)

            seen_in_doc: set[str] = set()
            for tok in content:
                if tok not in seen_in_doc:
                    seen_in_doc.add(tok)
                    doc_freq[tok] = doc_freq.get(tok, 0) + 1
                    is_bigram_flag.setdefault(tok, False)
            for idx in range(len(content) - 1):
                w1, w2 = content[idx], content[idx + 1]
                if w1 == w2:
                    continue
                bg = f"{w1} {w2}"
                if bg not in seen_in_doc:
                    seen_in_doc.add(bg)
                    doc_freq[bg] = doc_freq.get(bg, 0) + 1
                    is_bigram_flag[bg] = True

        repeated = [(motif, df) for motif, df in doc_freq.items() if df >= 2]
        if not repeated:
            return []
        repeated.sort(key=lambda kv: (-kv[1], -int(is_bigram_flag.get(kv[0], False)), -len(kv[0]), kv[0]))

        chosen: list[str] = []
        covered_unigrams: set[str] = set()
        for motif, df in repeated:
            if is_bigram_flag.get(motif):
                chosen.append(motif)
                for part in motif.split():
                    covered_unigrams.add(part)
            else:
                if motif in covered_unigrams:
                    continue
                chosen.append(motif)
            if len(chosen) >= 6:
                break
        return chosen

    def record_event(
        self,
        event: str,
        summary: str = "",
        *,
        zone: str = "",
        sender: str = "",
        channel: str = "",
        chat_text: str = "",
    ) -> dict[str, Any]:
        """Update emotional vectors, episodic arc, and social ledger from a live WoW event."""
        ev = str(event or "").strip().lower()
        now = time.time()
        with self._lock:
            self._decay_locked(now)
            deltas = _EVENT_EMOTION_DELTAS.get(ev)
            if deltas:
                for axis, delta in deltas.items():
                    self._emotions[axis] = _clamp01(self._emotions.get(axis, 0.5) + delta)
            clean_sum = " ".join(str(summary or "").split()).strip()[:140]
            if clean_sum and ev not in {"subzone_enter", "idle_scheme"}:
                if not self._episodes or self._episodes[-1].get("summary") != clean_sum:
                    self._episodes.append({
                        "ts": round(now, 1),
                        "event": ev,
                        "zone": str(zone or "").strip()[:48],
                        "summary": clean_sum,
                    })
                    self._episodes = self._episodes[-8:]
            if ev in {
                "zone_enter", "level_up", "quest_ready", "quest_turned_in",
                "quest_accept", "quest_accepted", "quest_complete", "quest_completed",
            }:
                beat = clean_sum or (f"Entered {zone}." if ev == "zone_enter" and zone else ev.replace("_", " "))
                self._record_session_beat_locked(beat, now=now)
            if sender and not _is_noisy_ad_sender(channel, chat_text or clean_sum):
                self._touch_person_locked(
                    sender,
                    zone=zone,
                    channel=channel,
                    snippet=chat_text or clean_sum,
                    affinity_delta=0.05 if ev in {"chat_mention", "social_mention"} else 0.02,
                    now=now,
                )
            mood_key, mood_desc = self._derive_mood_locked()
            self._save_locked(now=now)
            return {"mood": mood_key, "mood_desc": mood_desc, "emotions": dict(self._emotions)}

    def _touch_person_locked(
        self,
        name: str,
        *,
        zone: str = "",
        channel: str = "",
        snippet: str = "",
        affinity_delta: float = 0.0,
        squancher_replied: bool = False,
        race: str = "",
        class_name: str = "",
        guild: str = "",
        rp_tag: str = "",
        rp_name: str = "",
        running_bit: str = "",
        outcome: str = "",
        increment_seen: bool = True,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        clean = _clean_person_name(name)
        if not clean or clean.lower() in {"squancher", "unknown", "player", "self"}:
            return None
        if not squancher_replied and _is_noisy_ad_sender(channel, snippet):
            return None
        key = clean.lower()
        ts = float(now) if now is not None else time.time()
        rec = self._people.get(key)
        if rec is None:
            rec = _normalize_person_record(clean, {"last_seen_ts": ts})
            self._people[key] = rec
        else:
            rec = _normalize_person_record(clean, rec)
            self._people[key] = rec
        rec["name"] = clean[:48]
        if increment_seen:
            rec["seen_count"] = _safe_int(rec.get("seen_count"), 0) + 1
        if squancher_replied:
            rec["replies_sent"] = _safe_int(rec.get("replies_sent"), 0) + 1
            rec["last_replied_ts"] = round(ts, 2)
        rec["affinity"] = max(-1.0, min(1.0, round(_safe_float(rec.get("affinity"), 0.0) + affinity_delta, 3)))
        if zone:
            rec["last_zone"] = str(zone).strip()[:48]
        if channel:
            rec["last_channel"] = str(channel).strip().upper()[:16]
        if snippet:
            rec["last_snippet"] = " ".join(str(snippet).split()).strip()[:110]
        if race:
            rec["race"] = str(race).strip()[:32]
        if class_name:
            rec["class_name"] = str(class_name).strip()[:32]
        if guild:
            rec["guild"] = str(guild).strip()[:48]
        if rp_tag:
            rec["rp_tag"] = str(rp_tag).strip()[:32]
        if rp_name:
            rec["rp_name"] = str(rp_name).strip()[:48]
        if outcome:
            rec["last_outcome"] = " ".join(str(outcome).split()).strip()[:110]
        if running_bit:
            bit_clean = " ".join(str(running_bit).split()).strip()[:90]
            if bit_clean:
                bits = [b for b in list(rec.get("running_bits") or []) if b.lower() != bit_clean.lower()]
                bits.append(bit_clean)
                rec["running_bits"] = bits[-3:]
        rec["last_seen_ts"] = round(ts, 1)
        return rec

    def get_person_rule(self, name: str) -> dict[str, Any]:
        """Return group-chat rule + dossier fields for a player without mutating state."""
        clean = _clean_person_name(name)
        key = clean.lower()
        with self._lock:
            rec = self._people.get(key)
            if rec is None:
                return _normalize_person_record(clean or "Unknown", None)
            return _copy_person_record(_normalize_person_record(clean, rec))

    def set_person_rule(
        self,
        name: str,
        *,
        muted: bool | None = None,
        stance: str | None = None,
        talkativeness: float | None = None,
        cooldown_s: float | None = None,
    ) -> dict[str, Any]:
        """Set per-player group-chat rule overrides and protect the entry from eviction."""
        clean = _clean_person_name(name)
        if not clean:
            return _normalize_person_record("Unknown", None)
        key = clean.lower()
        with self._lock:
            rec = _normalize_person_record(clean, self._people.get(key))
            if muted is not None:
                rec["muted"] = bool(muted)
            if stance is not None:
                st_val = str(stance).strip().lower()
                if st_val in _VALID_STANCES:
                    rec["stance"] = st_val
            if talkativeness is not None and not isinstance(talkativeness, bool):
                rec["talkativeness"] = round(max(0.0, min(2.0, _safe_float(talkativeness, rec["talkativeness"]))), 3)
            if cooldown_s is not None and not isinstance(cooldown_s, bool):
                cd_val = _safe_float(cooldown_s, -1.0)
                rec["cooldown_s"] = round(cd_val, 2) if cd_val > 0.0 else None
            rec["custom_rule"] = True
            self._people[key] = rec
            self._save_locked()
            return _copy_person_record(rec)

    def can_reply_to_person(
        self,
        name: str,
        *,
        is_direct: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Check whether Squancher is allowed to reply to a given player right now."""
        clean = _clean_person_name(name)
        key = clean.lower()
        ts = float(now) if now is not None else time.time()
        with self._lock:
            raw = self._people.get(key)
            if raw is None:
                return True, "ok"
            rec = _normalize_person_record(clean, raw)
            if rec["muted"] or rec["stance"] == "ignored" or rec["talkativeness"] <= 0.0:
                return False, "muted"
            if rec["stance"] == "ooc" and not is_direct:
                return False, "ooc"
            cd = rec["cooldown_s"]
            last_rep = rec["last_replied_ts"]
            if cd is not None and cd > 0.0 and last_rep > 0.0 and (ts - last_rep) < cd:
                return False, "person_cooldown"
            return True, "ok"

    def resolve_known_person(self, query: str, nearby_names: list[str] | None = None) -> str:
        """Case-insensitive exact/prefix/substring lookup against nearby_names then _people keys."""
        raw_q = str(query or "").strip()
        if not raw_q:
            return ""
        q = _clean_person_name(raw_q).lower()
        nearby_pairs: list[tuple[str, str]] = []
        for nm in nearby_names or []:
            disp = _clean_person_name(str(nm))
            if disp:
                nearby_pairs.append((disp.lower(), disp))

        with self._lock:
            people_pairs = [
                (k, str(v.get("name") or k))
                for k, v in self._people.items()
            ]

        for pool in (nearby_pairs, people_pairs):
            for cand_low, disp in pool:
                if cand_low == q:
                    return disp
            for cand_low, disp in pool:
                if cand_low.startswith(q):
                    return disp
            for cand_low, disp in pool:
                if q in cand_low:
                    return disp
        return raw_q

    def observe_person(
        self,
        name: str,
        *,
        race: str = "",
        class_name: str = "",
        guild: str = "",
        rp_tag: str = "",
        rp_name: str = "",
        zone: str = "",
        channel: str = "",
        snippet: str = "",
        running_bit: str = "",
        outcome: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Immediately record/update a player's micro-dossier from live observation."""
        ts = float(now) if now is not None else time.time()
        with self._lock:
            rec = self._touch_person_locked(
                name,
                zone=zone,
                channel=channel,
                snippet=snippet,
                race=race,
                class_name=class_name,
                guild=guild,
                rp_tag=rp_tag,
                rp_name=rp_name,
                running_bit=running_bit,
                outcome=outcome,
                now=ts,
            )
            if rec is None:
                return {}
            self._save_locked(now=ts)
            return _copy_person_record(rec)

    def record_person_reply(
        self,
        name: str,
        *,
        channel: str = "",
        zone: str = "",
        snippet: str = "",
        running_bit: str = "",
        outcome: str = "",
        rp_profile: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record a direct/group reply to a player, updating cooldown timestamp and micro-dossier."""
        ts = float(now) if now is not None else time.time()
        prof = rp_profile if isinstance(rp_profile, dict) else {}
        with self._lock:
            rec = self._touch_person_locked(
                name,
                zone=zone,
                channel=channel,
                snippet=snippet,
                affinity_delta=0.04,
                squancher_replied=True,
                race=str(prof.get("race") or ""),
                class_name=str(prof.get("class_name") or prof.get("class") or ""),
                guild=str(prof.get("guild") or ""),
                rp_tag=str(prof.get("rp_tag") or prof.get("tag") or ""),
                rp_name=str(prof.get("rp_name") or prof.get("full_name") or prof.get("title") or ""),
                running_bit=running_bit,
                outcome=outcome,
                increment_seen=False,
                now=ts,
            )
            if rec is None:
                return {}
            self._save_locked(now=ts)
            return _copy_person_record(rec)

    def record_turn_outcome(
        self,
        *,
        reply_text: str,
        sent_actions: list[dict[str, Any]] | None = None,
        live_context: dict[str, Any] | None = None,
        event: str = "",
    ) -> dict[str, Any]:
        """Record Squancher's completed reply for anti-repeat, social ledger, and 3D expression."""
        now = time.time()
        with self._lock:
            self._decay_locked(now)
            self._turn_counter += 1
            combined_out = " ".join(
                [str(reply_text or "")]
                + [str(a.get("text") or "") for a in (sent_actions or []) if isinstance(a, dict)]
            )
            if "squanchy" in combined_out.lower():
                self._last_squanchy_turn = self._turn_counter
            opener = _opener_signature(reply_text)
            if opener:
                self._recent_openers.append(opener)
                self._recent_openers = self._recent_openers[-8:]

            # Record concise turn output for cross-turn motif/trope detection
            out_parts: list[str] = []
            reply_clean = " ".join(str(reply_text or "").split()).strip()
            if reply_clean:
                out_parts.append(reply_clean)
            chat_texts: list[str] = []
            has_waypoint_or_panel = False
            for act in sent_actions or []:
                if not isinstance(act, dict):
                    continue
                act_kind = str(act.get("action") or "").strip().lower()
                if "waypoint" in act_kind or "panel" in act_kind or act.get("panel"):
                    has_waypoint_or_panel = True
                if act_kind == "do_emote":
                    continue
                act_txt = " ".join(str(act.get("text") or "").split()).strip()
                if act_txt:
                    chat_texts.append(act_txt)
                    if act_txt.lower() not in reply_clean.lower():
                        out_parts.append(act_txt)
            turn_out = " ".join(out_parts).strip()[:200]
            if turn_out:
                self._recent_outputs.append(turn_out)
                self._recent_outputs = self._recent_outputs[-12:]

            target_name = ""
            if sent_actions:
                self._emotions["restlessness"] = _clamp01(self._emotions["restlessness"] - 0.14)
                self._emotions["mischief"] = _clamp01(self._emotions["mischief"] + 0.04)
                zone = ""
                if isinstance(live_context, dict) and isinstance(live_context.get("player"), dict):
                    zone = str(live_context["player"].get("zone") or "")
                for act in sent_actions:
                    if isinstance(act, dict) and act.get("target") and str(act["target"]) not in {"-", "@target", "1", "2"}:
                        target_name = str(act["target"])
                        break
                tgt_meta: dict[str, Any] = {}
                if isinstance(live_context, dict):
                    tgt = live_context.get("target") if isinstance(live_context.get("target"), dict) else {}
                    if tgt.get("exists") and tgt.get("isPlayer"):
                        if not target_name and tgt.get("name"):
                            target_name = str(tgt["name"])
                        tgt_meta = tgt
                if target_name:
                    self._touch_person_locked(
                        target_name,
                        zone=zone,
                        snippet=str(sent_actions[-1].get("text") or ""),
                        affinity_delta=0.06,
                        squancher_replied=True,
                        race=str(tgt_meta.get("race") or ""),
                        class_name=str(tgt_meta.get("className") or tgt_meta.get("class") or ""),
                        guild=str(tgt_meta.get("guild") or ""),
                        now=now,
                    )

            # Auto-record notable session beats (chat exchange or waypoint/panel action)
            if chat_texts:
                first_chat = chat_texts[0][:80]
                if target_name:
                    self._record_session_beat_locked(f'Chatted with {target_name}: "{first_chat}"', now=now)
                else:
                    self._record_session_beat_locked(f'In-game chat: "{first_chat}"', now=now)
            elif has_waypoint_or_panel or str(event or "").strip().lower() in {"waypoint", "panel"}:
                self._record_session_beat_locked("Updated waypoint / tactical panel guidance.", now=now)

            mood_key, _ = self._derive_mood_locked()
            expr = classify_expression(
                combined_out or reply_text,
                mood_label=mood_key,
                event=event,
                sent_actions=sent_actions,
            )
            self._save_locked(now=now)
            return expr

    def _scan_lorebook_locked(self, scan_text: str, *, max_entries: int = 2) -> list[LoreEntry]:
        """SillyTavern World Info scan: primary/secondary/negative keys + probability + 1-hop recursion + sticky/cooldown."""
        hay = str(scan_text or "").lower()
        turn = self._turn_counter + 1
        active: dict[str, LoreEntry] = {}

        # 1. Retain sticky entries first (bypass cooldown & probability while sticky)
        for entry in _LOREBOOK:
            st = self._lore_state.get(entry.uid) or {}
            if int(st.get("sticky_until") or 0) >= turn:
                active[entry.uid] = entry

        def _matches(entry: LoreEntry, text_low: str) -> bool:
            if not any(k in text_low for k in entry.keys):
                return False
            if entry.secondary_keys and not any(k in text_low for k in entry.secondary_keys):
                return False
            if entry.negative_keys and any(k in text_low for k in entry.negative_keys):
                return False
            if entry.probability < 1.0:
                if _deterministic_roll(f"{entry.uid}:{turn}:{text_low[:40]}") > entry.probability:
                    return False
            return True

        # 2. Direct keyword scan (honoring cooldown)
        for entry in _LOREBOOK:
            if entry.uid in active:
                continue
            st = self._lore_state.get(entry.uid) or {}
            if int(st.get("cooldown_until") or 0) >= turn:
                continue
            if _matches(entry, hay):
                active[entry.uid] = entry

        # 3. 1-hop Recursive scan across newly activated entries' text
        if active:
            rec_hay = " ".join(e.content.lower() for e in active.values())
            for entry in _LOREBOOK:
                if entry.uid in active or entry.non_recursable:
                    continue
                st = self._lore_state.get(entry.uid) or {}
                if int(st.get("cooldown_until") or 0) >= turn:
                    continue
                if _matches(entry, rec_hay):
                    active[entry.uid] = entry

        picked = sorted(active.values(), key=lambda e: e.priority, reverse=True)[:max_entries]
        for entry in picked:
            st = self._lore_state.setdefault(entry.uid, {"sticky_until": 0, "cooldown_until": 0})
            if st["sticky_until"] < turn:
                st["sticky_until"] = turn + max(0, entry.sticky - 1)
                st["cooldown_until"] = st["sticky_until"] + max(1, entry.cooldown)
        return picked

    def _pick_comedy_lens_locked(self, scan_text: str) -> ComedyLens:
        """Select a fresh, non-repeating SillyTavern Guided Comedy Lens."""
        turn = self._turn_counter + 1
        squanchy_clear = (turn - self._last_squanchy_turn) >= 4
        recent = set(self._lens_history[-3:])
        candidates = [
            lens for lens in _COMEDY_LENSES
            if lens.uid not in recent and (not lens.requires_squanchy_clear or squanchy_clear)
        ]
        if not candidates:
            candidates = [lens for lens in _COMEDY_LENSES if not lens.requires_squanchy_clear or squanchy_clear]
        idx = int(_deterministic_roll(f"lens:{turn}:{scan_text[:60]}") * len(candidates)) % len(candidates)
        chosen = candidates[idx]
        self._lens_history.append(chosen.uid)
        self._lens_history = self._lens_history[-6:]
        self._last_lens = chosen.uid
        return chosen

    def _pick_running_gag_locked(self, scan_text: str, model_gags: list[str]) -> str:
        """Pick at most one contextually relevant running gag (with cooldown) so callbacks feel organic."""
        turn = self._turn_counter + 1
        hay = str(scan_text or "").lower()
        for gag in _DEFAULT_RUNNING_GAGS:
            uid = str(gag["uid"])
            if int(self._gag_cooldowns.get(uid) or 0) >= turn:
                continue
            if any(k in hay for k in gag["keys"]):
                self._gag_cooldowns[uid] = turn + 4
                return str(gag["text"])
        if model_gags:
            uid = "hindsight_gag_model"
            if int(self._gag_cooldowns.get(uid) or 0) < turn:
                idx = turn % len(model_gags)
                self._gag_cooldowns[uid] = turn + 5
                return model_gags[idx]
        return ""

    def build_post_history_note(
        self,
        *,
        user_text: str,
        live_context: dict[str, Any] | None = None,
        is_proactive: bool = False,
        is_chat_rp: bool = False,
    ) -> str:
        """Build a compact SillyTavern Depth-0 Author's Note + Comedy Director + Hybrid Lorebook + Graph Dossiers."""
        self._maybe_refresh_hindsight_entities()
        now = time.time()
        with self._lock:
            self._decay_locked(now)
            mood_key, mood_desc = self._derive_mood_locked()

            scan_bits = [str(user_text or "")]
            active_people_names: list[str] = []
            if isinstance(live_context, dict):
                pl = live_context.get("player") if isinstance(live_context.get("player"), dict) else {}
                cur_zone = str(pl.get("zone") or "").strip()
                for k in ("zone", "subZone", "subzone"):
                    if pl.get(k):
                        scan_bits.append(str(pl[k]))
                tgt = live_context.get("target") if isinstance(live_context.get("target"), dict) else {}
                if tgt.get("exists") and tgt.get("name"):
                    scan_bits.append(str(tgt["name"]))
                    active_people_names.append(str(tgt["name"]))
                fresh_chat_count = 0
                for ch in reversed(live_context.get("recentChat") or []):
                    if not isinstance(ch, dict):
                        continue
                    if not chat_entry_is_fresh(ch, current_zone=cur_zone, now=now):
                        continue
                    if ch.get("text"):
                        scan_bits.append(str(ch["text"])[:140])
                    if not ch.get("isSelf") and ch.get("sender"):
                        nm = str(ch["sender"]).strip()
                        if nm and nm not in active_people_names:
                            active_people_names.append(nm)
                    fresh_chat_count += 1
                    if fresh_chat_count >= 8:
                        break

            scan_corpus = " ".join(scan_bits)
            lore_hits = self._scan_lorebook_locked(scan_corpus, max_entries=2)
            vault_hits = self._scan_vault_lorebook_locked(scan_corpus, max_entries=1)
            lens = self._pick_comedy_lens_locked(scan_corpus)

            names_lower = [nm.split("-", 1)[0].strip().lower() for nm in active_people_names[:5] if nm]
            model_rel_hits, model_gags = self._cached_mental_model_lines(names_lower)
            gag_callback = self._pick_running_gag_locked(scan_corpus, model_gags)

            lines: list[str] = [
                f"[Roleplay Director · Mood: {mood_key} ({mood_desc}) | "
                f"mischief={self._emotions['mischief']:.2f}, absurdity={self._emotions['absurdity']:.2f}, "
                f"swagger={self._emotions['swagger']:.2f}, edge={self._emotions['irritation']:.2f}]",
                f"Comedy Lens ({lens.label}): {lens.cue}",
                "Tone Rule (Depth-0): Be genuinely SILLY, playful, goofy, and absurdly witty—like a chaotic Azeroth "
                "Florida-Man swamp-gremlin riffing for laughs, NOT a grumpy scolding drill sergeant! "
                "Avoid stern 'shut up / sharpen your blade / stop whining' lectures unless someone literally killed Squanchy.",
            ]

            # Situational SillyTavern `mes_example` pairs matching the turn context
            examples = _pick_situational_examples(
                user_text,
                is_chat_rp,
                live_context,
                turn=self._turn_counter,
            )
            lines.append(
                "Voice Calibration Examples:\n"
                + "\n".join(f"  - {ex[0]} -> {ex[1]}" for ex in examples)
            )

            if gag_callback:
                lines.append(f"Optional Callback Bit: {gag_callback}")

            # Rolling session recap (45m TTL, up to 4 bullets)
            self._prune_session_recap_locked(now)
            recent_recap = self._session_recap[-4:]
            if recent_recap:
                recap_lines = ["Session Recap:"]
                for item in recent_recap:
                    age_m = max(1, int(round((now - float(item.get("ts") or now)) / 60.0)))
                    recap_lines.append(f"  - [{age_m}m ago] {item['text']}")
                lines.append("\n".join(recap_lines))

            # Recent episodic continuity (last 3 notable beats within 45m)
            recent_ep = [
                ep for ep in self._episodes[-4:]
                if (now - float(ep.get("ts") or 0.0)) <= 2700.0
            ][-3:]
            if recent_ep:
                ep_strs = []
                for ep in recent_ep:
                    age_m = max(1, int(round((now - float(ep.get("ts") or now)) / 60.0)))
                    ep_strs.append(f"{age_m}m ago: {ep['summary']}")
                lines.append("Recent arc: " + " | ".join(ep_strs))

            # Immediate Per-Person Micro-Dossiers + Hindsight Entity Dossiers + Mental Model (max 3 people)
            user_low = str(user_text or "").lower()
            relevant_names = list(active_people_names)
            seen_cand: set[str] = {_clean_person_name(nm).lower() for nm in relevant_names if nm}
            if user_low:
                for k, rec in self._people.items():
                    if len(k) < 3 or k in seen_cand:
                        continue
                    disp = str(rec.get("name") or k)
                    if re.search(rf"\b{re.escape(k)}\b", user_low):
                        relevant_names.append(disp)
                        seen_cand.add(k)

            dossier_lines: list[str] = []
            seen_rel: set[str] = set()
            for nm in relevant_names:
                key = _clean_person_name(nm).lower()
                if not key or key in seen_rel:
                    continue
                bits: list[str] = []
                rec = self._people.get(key)
                if rec:
                    norm = _normalize_person_record(nm, rec)
                    id_parts = [p for p in (norm["race"], norm["class_name"]) if p]
                    if norm["guild"]:
                        id_parts.append(f"<{norm['guild']}>")
                    if norm["rp_name"] and norm["rp_name"].lower() != norm["name"].lower():
                        id_parts.append(f'RP "{norm["rp_name"]}"')
                    if norm["rp_tag"]:
                        id_parts.append(f"[{norm['rp_tag']}]")
                    if id_parts:
                        bits.append(" ".join(id_parts))
                    if norm["muted"]:
                        bits.append("MUTED")
                    elif norm["stance"] != "stranger":
                        bits.append(f"stance={norm['stance']}")
                    aff = norm["affinity"]
                    vibe = "buddy/banter" if aff >= 0.15 else ("rival/feud" if aff <= -0.15 else "familiar")
                    if norm["seen_count"] >= 1 or norm["replies_sent"] >= 1:
                        bits.append(f"seen {norm['seen_count']}x, {vibe}")
                    if norm["running_bits"]:
                        bits.append("bits: " + "; ".join(norm["running_bits"][-2:]))
                    if norm["last_outcome"]:
                        bits.append(f"outcome: {norm['last_outcome'][:55]}")
                    elif norm["last_snippet"]:
                        bits.append(f'last: "{norm["last_snippet"][:55]}"')
                ent = self._entity_cache.get(key)
                if ent and ent.get("summary"):
                    bits.append(f"Hindsight: {ent['summary'][:95]}")
                if bits:
                    seen_rel.add(key)
                    display_nm = str(rec.get("name") or nm) if rec else nm
                    dossier_lines.append(f"  - {display_nm}: {'; '.join(bits)}")
                if len(dossier_lines) >= 3:
                    break
            for mh in model_rel_hits[:2]:
                dossier_lines.append(f"  - Ledger: {mh}")
            if dossier_lines:
                lines.append("People Dossiers:\n" + "\n".join(dossier_lines))

            # Active Hybrid World Info (Deterministic Lorebook + Obsidience Vault/Graph)
            lore_chunks = [f"{e.title}: {e.content}" for e in lore_hits]
            for _ref, vtitle, vsnip in vault_hits:
                lore_chunks.append(f"Vault Lore ({vtitle}): {vsnip}")
            if lore_chunks:
                lines.append("Triggered World Info: " + " // ".join(lore_chunks))

            overused_motifs = self._extract_overused_motifs_locked()
            if overused_motifs:
                lines.append("Overused tropes (DO NOT repeat this turn): " + ", ".join(overused_motifs))

            # Anti-repeat opener & Squanchy spam guard
            fresh_bits: list[str] = []
            if self._recent_openers:
                banned = list(dict.fromkeys(self._recent_openers[-4:]))
                fresh_bits.append(f"do NOT start with recent openers ({', '.join(repr(b) for b in banned)})")
            if (self._turn_counter + 1 - self._last_squanchy_turn) < 3 and lens.uid != "boar_lawyer":
                fresh_bits.append("do NOT mention Squanchy this turn (mentioned recently)")
            if fresh_bits:
                lines.append(
                    "Freshness guard: " + "; ".join(fresh_bits) + ". "
                    + (
                        "Play directly off what just happened with a goofy twist."
                        if is_proactive
                        else "Keep it snappy, hilarious, and speakable."
                    )
                )

            self._save_locked(now=now)
            return "\n".join(lines)

    def gate_mood_hint(self, *, sender: str = "") -> str:
        """Compact 1-line mood/relationship hint for the proactive 1-token TASK_LANE gate."""
        now = time.time()
        with self._lock:
            self._decay_locked(now)
            mood_key, mood_desc = self._derive_mood_locked()
            bits = [
                f"Squancher mood right now: {mood_key} ({mood_desc}, "
                f"mischief={self._emotions['mischief']:.2f}, restlessness={self._emotions['restlessness']:.2f})."
            ]
            if sender:
                key = str(sender).split("-", 1)[0].strip().lower()
                rec = self._people.get(key)
                if rec and int(rec.get("seen_count") or 0) >= 2:
                    bits.append(f"Recurring player {rec['name']} (met {rec['seen_count']}x before).")
                elif key in self._entity_cache:
                    bits.append(f"Known in Hindsight memory: {self._entity_cache[key]['name']}.")
            return " ".join(bits)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._decay_locked()
            mood_key, mood_desc = self._derive_mood_locked()
            return {
                "mood": mood_key,
                "mood_desc": mood_desc,
                "emotions": {k: round(v, 3) for k, v in self._emotions.items()},
                "turn_counter": self._turn_counter,
                "last_lens": self._last_lens,
                "tracked_people": len(self._people),
                "hindsight_entities_cached": len(self._entity_cache),
                "last_vault_lore_refs": list(self._last_vault_refs),
                "recent_episodes": list(self._episodes[-4:]),
                "recent_openers": list(self._recent_openers[-4:]),
            }


LIVING_STATE = SquancherLivingState()
