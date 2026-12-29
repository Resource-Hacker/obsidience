-- Obsidience WoW Companion: combat-safe social/RP chat capture, live in-memory
-- RP context JSON copy box (ALT-F12), and hardware-event-safe RP chat/emote
-- delivery.

local addonName, addon = ...
addon = addon or _G.ObsidienceBridge or {}
_G.ObsidienceBridge = addon

local MAX_CHAT_LOG = 500
local MAX_RECENT_CHAT = 15
local MAX_GROUP_MEMBERS = 10
local MAX_CONTEXT_BYTES = 17500
local MAX_CHAT_MESSAGE_BYTES = 250
local MAX_STORED_TEXT_BYTES = 512
local COPY_DEBOUNCE_SECONDS = 0.25
local COPY_AUTOCLOSE_SECONDS = 0.55
local COPY_POST_CTRLC_DELAY = 0.05

local CHAT_EVENTS = {
  CHAT_MSG_SAY = "SAY",
  CHAT_MSG_YELL = "YELL",
  CHAT_MSG_EMOTE = "EMOTE",
  CHAT_MSG_TEXT_EMOTE = "TEXT_EMOTE",
  CHAT_MSG_WHISPER = "WHISPER",
  CHAT_MSG_WHISPER_INFORM = "WHISPER",
  CHAT_MSG_PARTY = "PARTY",
  CHAT_MSG_PARTY_LEADER = "PARTY",
  CHAT_MSG_RAID = "RAID",
  CHAT_MSG_RAID_LEADER = "RAID",
  CHAT_MSG_GUILD = "GUILD",
  CHAT_MSG_OFFICER = "OFFICER",
  CHAT_MSG_CHANNEL = "CHANNEL",
  CHAT_MSG_MONSTER_SAY = "MONSTER_SAY",
  CHAT_MSG_MONSTER_YELL = "MONSTER_YELL",
  CHAT_MSG_MONSTER_EMOTE = "MONSTER_EMOTE",
}

local ALLOWED_PUBLIC_CHANNELS = {
  general = true,
  trade = true,
  localdefense = true,
}

local MONSTER_EVENTS = {
  CHAT_MSG_MONSTER_SAY = true,
  CHAT_MSG_MONSTER_YELL = true,
  CHAT_MSG_MONSTER_EMOTE = true,
}

local MONSTER_CHANNELS = {
  MONSTER_SAY = true,
  MONSTER_YELL = true,
  MONSTER_EMOTE = true,
}

local ALLOWED_SEND_CHANNELS = {
  SAY = true,
  YELL = true,
  EMOTE = true,
  PARTY = true,
  RAID = true,
  GUILD = true,
  WHISPER = true,
  CHANNEL = true,
}

local copyTriggerBtn = nil
local copyBox = nil
local copyOpenedAt = nil
local copyCloseAt = nil
local copyClosing = false
local copyGen = 0
local lastCopyTriggerAt = nil

local function isSecret(v)
  return _G.issecretvalue and _G.issecretvalue(v) or false
end

local function public(v)
  if isSecret(v) or v == nil then return nil end
  return v
end

local function publicStr(v)
  if isSecret(v) or type(v) ~= "string" then return nil end
  return v
end

local function publicNum(v)
  if isSecret(v) or type(v) ~= "number" then return nil end
  if v ~= v or v == math.huge or v == -math.huge then return nil end
  return v
end

local function publicBool(v)
  if isSecret(v) or type(v) ~= "boolean" then return nil end
  return v
end

local function sanitizeArgs(n, i, ...)
  if i > n then return end
  local v = select(1, ...)
  if isSecret(v) then v = nil end
  if i == n then return v end
  return v, sanitizeArgs(n, i + 1, select(2, ...))
end

local function query(fn, ...)
  if type(fn) ~= "function" then return nil end
  local function packResults(ok, ...)
    if not ok then return nil end
    local n = select("#", ...)
    if n == 0 then return nil end
    if n > 24 then n = 24 end
    return sanitizeArgs(n, 1, ...)
  end
  return packResults(pcall(fn, ...))
end

local function nonEmptyStr(v)
  local s = publicStr(v)
  if s and s ~= "" then return s end
  return nil
end

local function toBool(v)
  local p = public(v)
  return p == true or p == 1
end

local function trim(s)
  if type(s) ~= "string" then return "" end
  return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function round(v, places)
  local n = publicNum(v)
  if not n then return nil end
  local mult = 10 ^ (places or 1)
  if n >= 0 then
    return math.floor(n * mult + 0.5) / mult
  end
  return math.ceil(n * mult - 0.5) / mult
end

local function nowEpoch()
  return publicNum(query(_G.time)) or 0
end

local function nowMono()
  return publicNum(query(_G.GetTime)) or 0
end

local function formatIso(ts)
  return nonEmptyStr(query(_G.date, "!%Y-%m-%dT%H:%M:%SZ", ts))
    or nonEmptyStr(query(_G.date, "!%Y-%m-%dT%H:%M:%SZ"))
    or tostring(ts)
end

local function truncateUtf8(s, maxBytes)
  if type(s) ~= "string" then return "" end
  if #s <= maxBytes then return s end
  local cut = maxBytes
  -- Step back over UTF-8 continuation bytes (10xxxxxx) so we never split a codepoint.
  while cut > 0 do
    local b = string.byte(s, cut + 1)
    if b and b >= 128 and b < 192 then
      cut = cut - 1
    else
      break
    end
  end
  return string.sub(s, 1, cut)
end

local function stripEscapes(raw)
  local s = publicStr(raw)
  if not s or s == "" then return "" end
  -- Unwrap hyperlinks first while keeping their readable label (e.g. [Item]).
  s = s:gsub("|H.-|h(.-)|h", "%1")
  -- Strip inline textures, atlases, and Battle.net protected tags.
  s = s:gsub("|T.-|t", "")
  s = s:gsub("|A:.-|a", "")
  s = s:gsub("|K.-|k", "")
  -- Strip hex ARGB color codes, modern named color codes, and color resets.
  s = s:gsub("|c%x%x%x%x%x%x%x%x", "")
  s = s:gsub("|cn[^:]+:", "")
  s = s:gsub("|r", "")
  -- Normalize newline escapes and escaped literal pipes.
  s = s:gsub("|n", " ")
  s = s:gsub("||", "|")
  -- Strip raw CR/LF/control bytes.
  s = s:gsub("[\r\n\t]+", " ")
  s = s:gsub("[%c]", "")
  return trim(s)
end

local function splitNameRealm(rawName, isMonster)
  local s = nonEmptyStr(rawName)
  if not s then return nil, nil end
  if isMonster then
    return s, nil
  end
  local name, realm = string.match(s, "^([^%-]+)%-(.+)$")
  if name and name ~= "" then
    return name, (realm ~= "" and realm or nil)
  end
  return s, nil
end

local function ensureChatDB()
  local db = (type(addon.EnsureDB) == "function") and addon:EnsureDB() or _G.ObsidienceDB
  if type(db) ~= "table" then
    db = {}
    _G.ObsidienceDB = db
  end
  if type(db.chatLog) ~= "table" then
    db.chatLog = {}
  end
  if type(db.chatSeq) ~= "number" or db.chatSeq < 0 then
    local maxSeq = 0
    for i = 1, #db.chatLog do
      local item = db.chatLog[i]
      if type(item) == "table" and type(item.seq) == "number" and item.seq > maxSeq then
        maxSeq = item.seq
      end
    end
    db.chatSeq = maxSeq
  end
  return db
end

-- Tiny self-contained Lua-to-JSON encoder.
-- Escapes '<', '>', and '&' as standard JSON \u00XX sequences so Wine's SAPI5
-- XML/SSML parser inside C_VoiceChat.SpeakText never truncates telemetry frames
-- containing chat hearts (<3), guild tags (<Guild>), or ampersands.
local JSON_ESCAPES = {
  ["\\"] = "\\\\",
  ['"'] = '\\"',
  ["\b"] = "\\b",
  ["\f"] = "\\f",
  ["\n"] = "\\n",
  ["\r"] = "\\r",
  ["\t"] = "\\t",
  ["<"] = "\\u003c",
  [">"] = "\\u003e",
  ["&"] = "\\u0026",
}

local function encodeJsonString(s)
  local escaped = s:gsub('[%z\1-\31\\"<>&]', function(ch)
    return JSON_ESCAPES[ch] or string.format("\\u%04x", string.byte(ch))
  end)
  return '"' .. escaped .. '"'
end

local function encodeJson(val, depth)
  depth = depth or 0
  if depth > 12 or isSecret(val) or val == nil then
    return "null"
  end

  local t = type(val)
  if t == "boolean" then
    return val and "true" or "false"
  elseif t == "number" then
    if val ~= val or val == math.huge or val == -math.huge then
      return "null"
    end
    if val == 0 then
      return "0"
    end
    if math.floor(val) == val and math.abs(val) < 1e15 then
      return string.format("%.0f", val)
    end
    return string.format("%.14g", val)
  elseif t == "string" then
    return encodeJsonString(val)
  elseif t == "table" then
    local count = 0
    local maxIdx = 0
    local isArray = true
    for k in pairs(val) do
      count = count + 1
      if type(k) == "number" and k >= 1 and math.floor(k) == k then
        if k > maxIdx then maxIdx = k end
      else
        isArray = false
      end
    end

    if count == 0 then
      return "[]"
    end

    if isArray and maxIdx == count then
      local parts = {}
      for i = 1, count do
        parts[i] = encodeJson(val[i], depth + 1)
      end
      return "[" .. table.concat(parts, ",") .. "]"
    end

    local keys = {}
    for k in pairs(val) do
      if type(k) == "string" and not isSecret(k) then
        keys[#keys + 1] = k
      end
    end
    table.sort(keys)
    local parts = {}
    for i = 1, #keys do
      local k = keys[i]
      local v = val[k]
      if v ~= nil and not isSecret(v) then
        parts[#parts + 1] = encodeJsonString(k) .. ":" .. encodeJson(v, depth + 1)
      end
    end
    return "{" .. table.concat(parts, ",") .. "}"
  end

  return "null"
end

local function collectWaypointLive()
  local wp = nil
  local usedOwnerApi = false
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.GetOwnerUserWaypoint) == "function" then
    local ok, ownerWp = pcall(sq.GetOwnerUserWaypoint, sq)
    if ok then
      usedOwnerApi = true
      wp = ownerWp
    end
  end
  local mapApi = _G.C_Map
  if not usedOwnerApi and mapApi and type(mapApi.HasUserWaypoint) == "function" and type(mapApi.GetUserWaypoint) == "function" then
    if toBool(query(mapApi.HasUserWaypoint)) then
      wp = query(mapApi.GetUserWaypoint)
    end
  end
  if isSecret(wp) or type(wp) ~= "table" then
    return nil
  end

  local uiMapId = publicNum(wp.uiMapID) or publicNum(wp.uiMapId)
  local pos = wp.position
  local px, py = nil, nil
  if not isSecret(pos) and type(pos) == "table" then
    if type(pos.GetXY) == "function" then
      px, py = query(pos.GetXY, pos)
    else
      px, py = publicNum(pos.x), publicNum(pos.y)
    end
  end
  px = publicNum(px)
  py = publicNum(py)
  if not (uiMapId and px and py) then
    return nil
  end

  local zone = nil
  if mapApi and type(mapApi.GetMapInfo) == "function" then
    local info = query(mapApi.GetMapInfo, uiMapId)
    if not isSecret(info) and type(info) == "table" then
      zone = nonEmptyStr(info.name)
    end
  end

  return {
    uiMapId = uiMapId,
    x = math.floor(px * 1000 + 0.5) / 10,
    y = math.floor(py * 1000 + 0.5) / 10,
    zone = zone,
  }
end

local function collectPlayerLive()
  local mapApi = _G.C_Map
  local uiMapId = mapApi and mapApi.GetBestMapForUnit and publicNum(query(mapApi.GetBestMapForUnit, "player")) or nil
  local x, y = nil, nil
  if uiMapId and mapApi.GetPlayerMapPosition then
    local pos = query(mapApi.GetPlayerMapPosition, uiMapId, "player")
    if type(pos) == "table" then
      local px, py = nil, nil
      if type(pos.GetXY) == "function" then
        px, py = query(pos.GetXY, pos)
      else
        px, py = publicNum(pos.x), publicNum(pos.y)
      end
      if publicNum(px) and publicNum(py) then
        x = round(px * 100, 1)
        y = round(py * 100, 1)
      end
    end
  end

  local hp = publicNum(query(_G.UnitHealth, "player"))
  local hpMax = publicNum(query(_G.UnitHealthMax, "player"))
  local healthPct = (hp and hpMax and hpMax > 0) and round((hp / hpMax) * 100, 1) or nil
  local copper = publicNum(query(_G.GetMoney))
  local unspentTalents = publicNum(query(_G.UnitCharacterPoints, "player"))
  if unspentTalents == nil then
    unspentTalents = publicNum(query(_G.GetUnspentTalentPoints))
  end

  local factionEn, factionLoc = query(_G.UnitFactionGroup, "player")
  local race = nonEmptyStr(query(_G.UnitRace, "player"))
  local className = nonEmptyStr(query(_G.UnitClass, "player"))
  local inCombat = toBool(query(_G.InCombatLockdown)) or toBool(query(_G.UnitAffectingCombat, "player"))
  local wp = collectWaypointLive()

  return {
    name = nonEmptyStr(query(_G.UnitName, "player")),
    realm = nonEmptyStr(query(_G.GetRealmName)),
    level = publicNum(query(_G.UnitLevel, "player")),
    race = race,
    class = className,
    faction = nonEmptyStr(factionEn) or nonEmptyStr(factionLoc),
    zone = nonEmptyStr(query(_G.GetRealZoneText)) or nonEmptyStr(query(_G.GetZoneText)),
    subzone = nonEmptyStr(query(_G.GetSubZoneText)),
    uiMapId = uiMapId,
    x = x,
    y = y,
    inCombat = inCombat,
    isResting = toBool(query(_G.IsResting)),
    isMounted = toBool(query(_G.IsMounted)),
    healthPct = healthPct,
    copper = copper,
    unspentTalents = unspentTalents,
    hasWaypoint = (wp ~= nil),
    waypoint = wp,
  }
end

local MSP_STATUS_CODES = {
  ["1"] = "OOC",
  ["2"] = "IC",
  ["3"] = "LFC",
  ["4"] = "STORYTELLER",
}

local function cleanRpField(raw, maxBytes)
  local s = nonEmptyStr(raw)
  if not s then return nil end
  local cleaned = trim(truncateUtf8(stripEscapes(s), maxBytes))
  return cleaned ~= "" and cleaned or nil
end

local function normalizeRpRealm(realm)
  local r = nonEmptyStr(realm)
  if not r then
    r = nonEmptyStr(query(_G.GetNormalizedRealmName)) or nonEmptyStr(query(_G.GetRealmName)) or ""
  end
  return (r:gsub("[%s%-']", ""))
end

local function isUnitToken(s)
  if s == "target" or s == "focus" or s == "mouseover" or s == "player" then
    return true
  end
  return string.match(s, "^party%d+$") ~= nil or string.match(s, "^raid%d+$") ~= nil
end

local function regionalUniqueNamesEnabled()
  if type(_G.RegionalUniqueNamesEnabled) == "function" then
    local ok, enabled = pcall(_G.RegionalUniqueNamesEnabled)
    if ok then return enabled == true end
  end
  local chomp = _G.AddOn_Chomp
  if type(chomp) == "table" and type(chomp.RegionalUniqueNamesEnabled) == "function" then
    local ok, enabled = pcall(chomp.RegionalUniqueNamesEnabled)
    if ok then return enabled == true end
  end
  return false
end

local function safeMspChar(mspChar, name)
  if type(mspChar) ~= "table" or type(name) ~= "string" or name == "" then
    return nil
  end
  local ok, entry = pcall(function() return mspChar[name] end)
  if ok and type(entry) == "table" then
    return entry
  end
  return nil
end

local function canonicalPlayerName(nameOrUnit)
  local s = nonEmptyStr(nameOrUnit)
  if not s then return nil, nil end
  local regional = regionalUniqueNamesEnabled()
  if isUnitToken(s) then
    if not toBool(query(_G.UnitExists, s)) or not toBool(query(_G.UnitIsPlayer, s)) then
      return nil, nil
    end
    local n, r = query(_G.UnitFullName, s)
    if not nonEmptyStr(n) then
      n, r = query(_G.UnitName, s)
    end
    n = nonEmptyStr(n)
    if not n then return nil, nil end
    if regional then
      -- WoW Forever uses "Firstname Surname" with no "-Realm" suffix.
      local stripped = string.match(n, "^([^%-]+)%-.+$") or n
      return stripped, stripped
    end
    local nr = normalizeRpRealm(r)
    return (nr ~= "" and (n .. "-" .. nr) or n), n
  end
  if regional then
    local stripped = string.match(s, "^([^%-]+)%-.+$") or s
    return stripped, stripped
  end
  local short, realm = string.match(s, "^([^%-]+)%-(.+)$")
  if short and short ~= "" then
    local nr = normalizeRpRealm(realm)
    return (nr ~= "" and (short .. "-" .. nr) or short), short
  end
  local nr = normalizeRpRealm(nil)
  return (nr ~= "" and (s .. "-" .. nr) or s), s
end

local function collectPlayerRpProfile(nameOrUnit, includeDescription)
  local key = nonEmptyStr(nameOrUnit)
  if not key then return nil end

  local raw = nil
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.GetRoleplayProfile) == "function" then
    local ok, prof = pcall(sq.GetRoleplayProfile, sq, key)
    if ok and type(prof) == "table" then
      raw = prof
    end
  elseif type(_G.msp) == "table" and type(_G.msp.char) == "table" then
    local full, short = canonicalPlayerName(key)
    local entry = full and safeMspChar(_G.msp.char, full) or nil
    if not entry and not isUnitToken(key) then
      entry = safeMspChar(_G.msp.char, key)
    end
    if type(entry) == "table" and type(entry.field) == "table" then
      local f = entry.field
      local va = cleanRpField(f.VA, 48)
      local na = cleanRpField(f.NA, 64)
      local nt = cleanRpField(f.NT, 80)
      local cu = cleanRpField(f.CU, 160)
      local co = cleanRpField(f.CO, 120)
      local de = cleanRpField(f.DE, 240)
      local hi = cleanRpField(f.HI, 240)
      local fc = trim(publicStr(f.FC) or "")
      local st = MSP_STATUS_CODES[fc]
      if va or na or nt or cu or st or de then
        raw = {
          name = na or cleanRpField(short, 64),
          title = nt,
          status = st or "IC",
          currently = cu,
          addon = va or "MSP",
          description = de or hi,
          oocNote = co,
        }
      end
    end
  end

  if type(raw) ~= "table" then
    return nil
  end

  local out = {
    name = cleanRpField(raw.name, 64),
    title = cleanRpField(raw.title, 80),
    status = cleanRpField(raw.status, 16),
    currently = cleanRpField(raw.currently, 160),
    addon = cleanRpField(raw.addon, 48),
  }
  if includeDescription == true then
    out.description = cleanRpField(raw.description, 240)
    out.oocNote = cleanRpField(raw.oocNote, 120)
  end
  if not (out.name or out.title or out.status or out.currently or out.addon or out.description or out.oocNote) then
    return nil
  end
  return out
end

local function compactChatRp(prof)
  if type(prof) ~= "table" then return nil end
  local out = {
    name = cleanRpField(prof.name, 64),
    status = cleanRpField(prof.status, 16),
    currently = cleanRpField(prof.currently, 160),
  }
  if not (out.name or out.status or out.currently) then
    return nil
  end
  return out
end

local function collectTargetLive()
  if not toBool(query(_G.UnitExists, "target")) then
    return { exists = false }
  end

  local tName, tRealm = query(_G.UnitName, "target")
  local factionEn, factionLoc = query(_G.UnitFactionGroup, "target")
  local guildName = nonEmptyStr(query(_G.GetGuildInfo, "target"))
  local isPlayer = toBool(query(_G.UnitIsPlayer, "target"))

  local target = {
    exists = true,
    name = nonEmptyStr(tName),
    realm = nonEmptyStr(tRealm),
    race = nonEmptyStr(query(_G.UnitRace, "target")),
    class = nonEmptyStr(query(_G.UnitClass, "target")),
    level = publicNum(query(_G.UnitLevel, "target")),
    faction = nonEmptyStr(factionEn) or nonEmptyStr(factionLoc),
    guild = guildName,
    isPlayer = isPlayer,
    isEnemy = toBool(query(_G.UnitIsEnemy, "player", "target")),
    isFriend = toBool(query(_G.UnitIsFriend, "player", "target")),
    isDead = toBool(query(_G.UnitIsDeadOrGhost, "target")),
    reaction = publicNum(query(_G.UnitReaction, "target", "player")),
    creatureType = nonEmptyStr(query(_G.UnitCreatureType, "target")),
  }
  if isPlayer then
    target.rp = collectPlayerRpProfile("target", true)
  end
  return target
end

local function collectPetLive()
  if not toBool(query(_G.UnitExists, "pet")) then
    return nil
  end
  local hp = publicNum(query(_G.UnitHealth, "pet"))
  local hpMax = publicNum(query(_G.UnitHealthMax, "pet"))
  local hpPct = nil
  if hp and hpMax and hpMax > 0 then
    hpPct = math.floor(((hp / hpMax) * 100) + 0.5)
  end
  local dead = toBool(query(_G.UnitIsDeadOrGhost, "pet")) or (hp ~= nil and hp <= 0)
  return {
    exists = true,
    name = nonEmptyStr(query(_G.UnitName, "pet")) or "Squanchy",
    isDead = dead,
    healthPct = hpPct,
  }
end

local function collectGroupLive()
  local inRaid = toBool(query(_G.IsInRaid))
  local size = publicNum(query(_G.GetNumGroupMembers)) or 0
  local inGroup = toBool(query(_G.IsInGroup)) or inRaid or size > 0
  local members = {}

  if inGroup then
    local prefix = inRaid and "raid" or "party"
    local scanMax = inRaid and math.min(math.max(size, 40), 40) or 4
    for i = 1, scanMax do
      if #members >= MAX_GROUP_MEMBERS then break end
      local unit = prefix .. tostring(i)
      if toBool(query(_G.UnitExists, unit)) and not toBool(query(_G.UnitIsUnit, unit, "player")) then
        local mName = nonEmptyStr(query(_G.UnitName, unit))
        if mName then
          members[#members + 1] = {
            name = mName,
            class = nonEmptyStr(query(_G.UnitClass, unit)),
            level = publicNum(query(_G.UnitLevel, unit)),
            isDead = toBool(query(_G.UnitIsDeadOrGhost, unit)),
          }
        end
      end
    end
  end

  return {
    inGroup = inGroup,
    inRaid = inRaid,
    size = size,
    members = members,
  }
end

local CHANNEL_CONTEXT_LIMITS = {
  SAY = 8,
  WHISPER = 6,
  PARTY = 8,
  RAID = 8,
  GUILD = 5,
  YELL = 4,
  EMOTE = 4,
  MONSTER = 4,
  ["CHANNEL:1"] = 4,
  ["CHANNEL:2"] = 4,
}

local function chatBucketKey(e)
  local ch = nonEmptyStr(e.channel) or "OTHER"
  if ch == "TEXT_EMOTE" then
    return "EMOTE"
  elseif ch == "MONSTER_SAY" or ch == "MONSTER_YELL" or ch == "MONSTER_EMOTE" then
    return "MONSTER"
  elseif ch == "CHANNEL" then
    local idx = publicNum(e.channelIndex)
    if idx then
      return "CHANNEL:" .. tostring(math.floor(idx))
    end
    local cname = nonEmptyStr(e.channelName)
    if cname then
      local base = string.lower(trim(string.match(cname, "^([^%-]+)") or cname))
      if base == "general" then return "CHANNEL:1" end
      if base == "trade" then return "CHANNEL:2" end
      return "CHANNEL:" .. base
    end
    return "CHANNEL:other"
  end
  return ch
end

local function collectRecentChat(db)
  local log = db.chatLog
  if type(log) ~= "table" or #log == 0 then
    return {}
  end
  -- Keep the last X rows of EACH active channel independently so noisy Trade,
  -- General, Guild, or NPC chatter can never evict /say, /whisper, or /party.
  local selected = {}
  local counts = {}
  local totalTaken = 0
  local MAX_TOTAL = 40
  for i = #log, 1, -1 do
    local e = log[i]
    if type(e) == "table" then
      local bucket = chatBucketKey(e)
      local limit = CHANNEL_CONTEXT_LIMITS[bucket] or 3
      local cur = counts[bucket] or 0
      if cur < limit then
        counts[bucket] = cur + 1
        totalTaken = totalTaken + 1
        local entryRp = compactChatRp(e.rp)
        if not entryRp and e.isSelf ~= true and not MONSTER_CHANNELS[e.channel] then
          local sName = nonEmptyStr(e.sender)
          if sName then
            local sRealm = nonEmptyStr(e.realm)
            local fullSender = (not regionalUniqueNamesEnabled() and sRealm) and (sName .. "-" .. sRealm) or sName
            local okRp, prof = pcall(collectPlayerRpProfile, fullSender, false)
            if okRp and type(prof) == "table" then
              entryRp = compactChatRp(prof)
              if entryRp then
                e.rp = entryRp
              end
            end
          end
        end
        selected[#selected + 1] = {
          seq = publicNum(e.seq),
          ts = publicNum(e.ts),
          channel = nonEmptyStr(e.channel),
          channelIndex = publicNum(e.channelIndex),
          channelName = nonEmptyStr(e.channelName),
          sender = nonEmptyStr(e.sender),
          text = nonEmptyStr(e.text) or "",
          isSelf = e.isSelf == true,
          target = nonEmptyStr(e.target),
          zone = nonEmptyStr(e.zone),
          rp = entryRp,
        }
        if totalTaken >= MAX_TOTAL then
          break
        end
      end
    end
  end
  -- Restore chronological order (oldest -> newest).
  local out = {}
  for i = #selected, 1, -1 do
    out[#out + 1] = selected[i]
  end
  return out
end

local function collectRoleplayLive()
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.GetRoleplaySettings) == "function") then
    return nil
  end
  local ok, raw = pcall(sq.GetRoleplaySettings, sq)
  if not ok or type(raw) ~= "table" then
    return nil
  end
  local out = {
    lookingForGuild = raw.lookingForGuild == true,
    guildDeclineStyle = nonEmptyStr(raw.guildDeclineStyle) or "firm",
    guildNote = truncateUtf8(trim(publicStr(raw.guildNote) or ""), 180),
    trackPeople = raw.trackPeople ~= false,
    friendAddMode = nonEmptyStr(raw.friendAddMode) or "prompt",
    autoAddFriends = raw.autoAddFriends == true,
    readerChatButton = raw.readerChatButton ~= false,
  }
  if publicBool(raw.roleplayActive) ~= nil then
    out.roleplayActive = raw.roleplayActive == true
  end
  if publicBool(raw.narrateSelfChat) ~= nil then
    out.narrateSelfChat = raw.narrateSelfChat == true
  end
  if nonEmptyStr(raw.rpStatus) then
    local st = string.lower(trim(raw.rpStatus))
    if st == "ic" or st == "lfc" or st == "ooc" then
      out.rpStatus = st
    end
  end
  if publicStr(raw.rpCurrently) ~= nil then
    out.rpCurrently = trim(truncateUtf8(stripEscapes(raw.rpCurrently), 160))
  end
  if publicBool(raw.rpMapScanVisible) ~= nil then
    out.rpMapScanVisible = raw.rpMapScanVisible == true
  end
  return out
end

local function collectReaderOpenLive()
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.IsCompanionReaderOpen) == "function") then
    return nil
  end
  local ok, open = pcall(sq.IsCompanionReaderOpen, sq)
  if not ok then
    return nil
  end
  return open == true
end

local function collectPeopleTalkedToLive(limit)
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.GetCompanionPeople) == "function") then
    return nil
  end
  local ok, raw = pcall(sq.GetCompanionPeople, sq, limit or 12)
  if not ok or type(raw) ~= "table" then
    return nil
  end
  local out = {}
  local maxN = math.min(#raw, limit or 12)
  for i = 1, maxN do
    local p = raw[i]
    if type(p) == "table" then
      local name = nonEmptyStr(p.name)
      if name then
        out[#out + 1] = {
          name = truncateUtf8(name, 48),
          race = nonEmptyStr(p.race),
          className = nonEmptyStr(p.className) or nonEmptyStr(p.classFile),
          guild = nonEmptyStr(p.guild) and truncateUtf8(nonEmptyStr(p.guild), 48) or nil,
          zone = nonEmptyStr(p.zone) and truncateUtf8(nonEmptyStr(p.zone), 48) or nil,
          interactions = publicNum(p.interactions),
          stance = nonEmptyStr(p.stance),
          addedFriend = (p.addedFriend == true) or nil,
          friendTag = nonEmptyStr(p.friendTag),
          note = nonEmptyStr(p.note) and truncateUtf8(nonEmptyStr(p.note), 120) or nil,
          lastSeen = publicNum(p.lastSeen),
        }
      end
    end
  end
  return out
end

local function collectNearbyRoleplayersLive(limit)
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.GetNearbyRoleplayers) == "function") then
    return nil
  end
  local cap = limit or 8
  if cap > 8 then cap = 8 end
  local ok, raw = pcall(sq.GetNearbyRoleplayers, sq, cap)
  if not ok or type(raw) ~= "table" then
    return nil
  end
  local out = {}
  local maxN = math.min(#raw, cap)
  for i = 1, maxN do
    local p = raw[i]
    if type(p) == "table" then
      local name = cleanRpField(p.name, 64)
      local shortName = cleanRpField(p.shortName, 48)
      local fullName = cleanRpField(p.fullName, 64)
      if name or shortName or fullName then
        out[#out + 1] = {
          name = name or shortName or fullName,
          shortName = shortName,
          fullName = fullName,
          title = cleanRpField(p.title, 80),
          status = cleanRpField(p.status, 16),
          currently = cleanRpField(p.currently, 160),
          addon = cleanRpField(p.addon, 48),
        }
      end
    end
  end
  return out
end

local function collectSelfRpLive()
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.GetSelfRoleplayProfile) == "function") then
    return nil
  end
  local ok, raw = pcall(sq.GetSelfRoleplayProfile, sq)
  if not ok or type(raw) ~= "table" then
    return nil
  end
  local externalTRP3
  if publicBool(raw.externalTRP3) ~= nil then
    externalTRP3 = raw.externalTRP3 == true
  else
    externalTRP3 = type(_G.TRP3_API) == "table" and type(_G.TRP3_API.register) == "table"
  end
  local out = {
    name = cleanRpField(raw.name, 64),
    title = cleanRpField(raw.title, 80),
    status = cleanRpField(raw.status, 16),
    currently = cleanRpField(raw.currently, 160),
    addon = cleanRpField(raw.addon, 48),
    externalTRP3 = externalTRP3,
  }
  if not (out.name or out.title or out.status or out.currently) then
    return nil
  end
  return out
end

local function collectQuestsLive()
  local hpMax = publicNum(query(_G.UnitHealthMax, "player")) or 0
  if hpMax <= 0 then
    return nil
  end
  local quests = {}
  local qLog = _G.C_QuestLog
  if qLog and type(qLog.GetNumQuestLogEntries) == "function" and type(qLog.GetInfo) == "function" then
    local numEntries = publicNum(query(qLog.GetNumQuestLogEntries)) or 0
    local currentHeader = nil
    for i = 1, numEntries do
      local info = query(qLog.GetInfo, i)
      if type(info) == "table" then
        if info.isHeader then
          currentHeader = nonEmptyStr(info.title)
        elseif not info.isHidden and #quests < 25 then
          local qid = publicNum(info.questID)
          local title = nonEmptyStr(info.title)
          if title then
            local isComplete = nil
            if qid and type(qLog.IsComplete) == "function" then
              isComplete = publicBool(query(qLog.IsComplete, qid))
            end
            if isComplete == nil then
              isComplete = publicBool(info.isComplete) or false
            end
            local objs = nil
            if qid and type(qLog.GetQuestObjectives) == "function" then
              local rawObjs = query(qLog.GetQuestObjectives, qid)
              if type(rawObjs) == "table" then
                objs = {}
                local limit = isComplete and 2 or 3
                for _, obj in ipairs(rawObjs) do
                  if #objs >= limit then break end
                  if type(obj) == "table" and nonEmptyStr(obj.text) and (isComplete or not (obj.finished == true)) then
                    objs[#objs + 1] = truncateUtf8(stripEscapes(obj.text), 220)
                  end
                end
                if #objs == 0 then objs = nil end
              end
            end
            quests[#quests + 1] = {
              questId = qid,
              title = truncateUtf8(stripEscapes(title), 80),
              level = publicNum(info.level),
              header = currentHeader and truncateUtf8(stripEscapes(currentHeader), 40) or nil,
              isComplete = isComplete == true,
              objectives = objs,
            }
          end
        end
      end
    end
    return quests
  end

  if type(_G.GetNumQuestLogEntries) == "function" and type(_G.GetQuestLogTitle) == "function" then
    local numEntries = publicNum(query(_G.GetNumQuestLogEntries)) or 0
    local currentHeader = nil
    for i = 1, numEntries do
      local title, level, _, isHeader, _, isComplete, _, questId = query(_G.GetQuestLogTitle, i)
      if isHeader == true or isHeader == 1 then
        currentHeader = nonEmptyStr(title)
      elseif nonEmptyStr(title) and #quests < 25 then
        local done = (isComplete == 1 or isComplete == true) and true or false
        local objs = nil
        if not done then
          local numObj = publicNum(query(_G.GetNumQuestLeaderBoards, i)) or 0
          if numObj > 0 then
            objs = {}
            for j = 1, numObj do
              if #objs >= 3 then break end
              local desc, _, finished = query(_G.GetQuestLogLeaderBoard, j, i)
              if nonEmptyStr(desc) and not (finished == true or finished == 1) then
                objs[#objs + 1] = truncateUtf8(stripEscapes(desc), 220)
              end
            end
            if #objs == 0 then objs = nil end
          end
        end
        quests[#quests + 1] = {
          questId = publicNum(questId),
          title = truncateUtf8(stripEscapes(title), 80),
          level = publicNum(level),
          header = currentHeader and truncateUtf8(stripEscapes(currentHeader), 40) or nil,
          isComplete = done,
          objectives = objs,
        }
      end
    end
    return quests
  end

  return nil
end

local function collectProfessionsLive()
  local hpMax = publicNum(query(_G.UnitHealthMax, "player")) or 0
  if hpMax <= 0 then
    return nil
  end
  local primary = {}
  local secondary = {}

  local numSkills = publicNum(query(_G.GetNumSkillLines))
  if numSkills and numSkills > 0 and type(_G.GetSkillLineInfo) == "function" then
    local currentHeader = ""
    for i = 1, numSkills do
      local skillName, isHeader, _, rank, _, _, maxRank, isAbandonable = query(_G.GetSkillLineInfo, i)
      local cleanName = nonEmptyStr(skillName)
      if cleanName then
        if isHeader == true or isHeader == 1 then
          currentHeader = cleanName
        else
          local h = string.lower(currentHeader)
          local bucket = nil
          if string.find(h, "secondary", 1, true) then
            bucket = secondary
          elseif string.find(h, "profession", 1, true) or string.find(h, "trade", 1, true) or isAbandonable == true or isAbandonable == 1 then
            bucket = primary
          end
          if bucket and #bucket < 8 then
            bucket[#bucket + 1] = {
              name = truncateUtf8(cleanName, 40),
              rank = publicNum(rank) or 0,
              maxRank = publicNum(maxRank) or 0,
            }
          end
        end
      end
    end
  elseif type(_G.GetProfessions) == "function" and type(_G.GetProfessionInfo) == "function" then
    local p1, p2, arch, fish, cook, aid = query(_G.GetProfessions)
    local function addProf(idx, bucket)
      if not publicNum(idx) then return end
      local pName, _, rank, maxRank = query(_G.GetProfessionInfo, idx)
      if nonEmptyStr(pName) then
        bucket[#bucket + 1] = {
          name = truncateUtf8(pName, 40),
          rank = publicNum(rank) or 0,
          maxRank = publicNum(maxRank) or 0,
        }
      end
    end
    addProf(p1, primary)
    addProf(p2, primary)
    addProf(arch, secondary)
    addProf(fish, secondary)
    addProf(cook, secondary)
    addProf(aid, secondary)
  end

  if #primary == 0 and #secondary == 0 then
    return nil
  end
  return {
    primary = primary,
    secondary = secondary,
  }
end

local function collectSpokenSpeakingLive()
  local spoken = _G.Spoken
  if type(spoken) == "table" then
    local isPaused = false
    if type(spoken.IsPaused) == "function" then
      local okP, paused = pcall(spoken.IsPaused, spoken)
      if okP and paused == true then
        isPaused = true
      end
    end
    if not isPaused then
      if type(spoken.IsPlaying) == "function" then
        local okPl, playing = pcall(spoken.IsPlaying, spoken)
        if okPl and playing == true then
          return true
        end
      end
      if type(spoken.GetNowPlaying) == "function" then
        local okNp, clip = pcall(spoken.GetNowPlaying, spoken)
        if okNp and clip ~= nil then
          return true
        end
      end
      if type(spoken.GetQueueSize) == "function" then
        local okQs, qSize = pcall(spoken.GetQueueSize, spoken)
        if okQs and type(qSize) == "number" and qSize > 0 then
          return true
        end
      end
    end
  end
  local sp = _G.SpokenPlayers
  local spSpeech = type(sp) == "table" and type(sp.Speech) == "table" and sp.Speech or nil
  if spSpeech then
    if type(spSpeech.active) == "table" and #spSpeech.active > 0 then
      for i = 1, #spSpeech.active do
        local line = spSpeech.active[i]
        if type(line) == "table" and not line.done then
          return true
        end
      end
    end
    if type(spSpeech.pending) == "table" and #spSpeech.pending > 0 then
      return true
    end
  end
  return false
end

function addon:BuildLiveContextJson()
  local db = ensureChatDB()
  local ts = nowEpoch()
  local ctx = {
    schema = "obsidience.live-context.v1",
    ts = ts,
    iso = formatIso(ts),
    chatSeq = db.chatSeq or 0,
    player = collectPlayerLive(),
    target = collectTargetLive(),
    pet = collectPetLive(),
    group = collectGroupLive(),
    recentChat = collectRecentChat(db),
  }

  local quests = collectQuestsLive()
  if quests ~= nil then
    ctx.quests = quests
  end
  local profs = collectProfessionsLive()
  if profs ~= nil then
    ctx.professions = profs
  end
  local rp = collectRoleplayLive()
  if rp ~= nil then
    ctx.roleplay = rp
  end
  local readerOpen = collectReaderOpenLive()
  if readerOpen ~= nil then
    ctx.readerOpen = readerOpen
  end
  ctx.spokenSpeaking = collectSpokenSpeakingLive()
  local people = collectPeopleTalkedToLive(12)
  if people ~= nil and #people > 0 then
    ctx.peopleTalkedTo = people
  end
  local nearbyRp = collectNearbyRoleplayersLive(8)
  if nearbyRp ~= nil and #nearbyRp > 0 then
    ctx.nearbyRoleplayers = nearbyRp
  end
  local selfRp = collectSelfRpLive()
  if selfRp ~= nil then
    ctx.selfRp = selfRp
  end

  local encoded = encodeJson(ctx)
  -- Strictly bound payload below MAX_CONTEXT_BYTES: trim target.rp.description
  -- first, then nearbyRoleplayers, then peopleTalkedTo, then oldest recentChat
  -- entries, then group members, then quest objectives.
  if #encoded > MAX_CONTEXT_BYTES and type(ctx.target) == "table" and type(ctx.target.rp) == "table" and ctx.target.rp.description ~= nil then
    ctx.target.rp.description = nil
    encoded = encodeJson(ctx)
  end
  while #encoded > MAX_CONTEXT_BYTES and type(ctx.nearbyRoleplayers) == "table" and #ctx.nearbyRoleplayers > 0 do
    table.remove(ctx.nearbyRoleplayers)
    if #ctx.nearbyRoleplayers == 0 then
      ctx.nearbyRoleplayers = nil
    end
    encoded = encodeJson(ctx)
  end
  while #encoded > MAX_CONTEXT_BYTES and type(ctx.peopleTalkedTo) == "table" and #ctx.peopleTalkedTo > 0 do
    table.remove(ctx.peopleTalkedTo)
    if #ctx.peopleTalkedTo == 0 then
      ctx.peopleTalkedTo = nil
    end
    encoded = encodeJson(ctx)
  end
  while #encoded > MAX_CONTEXT_BYTES and #ctx.recentChat > 0 do
    table.remove(ctx.recentChat, 1)
    encoded = encodeJson(ctx)
  end
  while #encoded > MAX_CONTEXT_BYTES and #ctx.group.members > 0 do
    table.remove(ctx.group.members)
    encoded = encodeJson(ctx)
  end
  if #encoded > MAX_CONTEXT_BYTES and type(ctx.quests) == "table" then
    for i = 1, #ctx.quests do
      ctx.quests[i].objectives = nil
    end
    encoded = encodeJson(ctx)
  end
  return encoded
end

local function closeCopyBox()
  copyOpenedAt = nil
  copyCloseAt = nil
  copyClosing = false
  if copyBox then
    copyBox:SetText("")
    copyBox:ClearFocus()
    copyBox:Hide()
  end
end

local function ensureCopyBox()
  if copyBox then return copyBox end
  local box = CreateFrame("EditBox", "ObsidienceBridgeCopyBox", UIParent)
  box:SetSize(240, 20)
  box:SetPoint("TOP", UIParent, "TOP", 0, -40)
  box:SetFrameStrata("DIALOG")
  box:SetFontObject("ChatFontNormal")
  box:SetAutoFocus(false)
  box:SetMultiLine(false)
  box:SetMaxLetters(0)
  box:SetAlpha(0.01)
  box:EnableMouse(false)
  box:EnableKeyboard(true)

  box:SetScript("OnEscapePressed", closeCopyBox)
  box:SetScript("OnEditFocusLost", function()
    if copyOpenedAt then
      closeCopyBox()
    end
  end)
  box:SetScript("OnKeyDown", function(_, key)
    if copyClosing then return end
    local k = publicStr(key)
    if k and string.upper(k) == "C" and toBool(query(_G.IsControlKeyDown)) then
      copyClosing = true
      local myGen = copyGen
      if _G.C_Timer and type(_G.C_Timer.After) == "function" then
        _G.C_Timer.After(COPY_POST_CTRLC_DELAY, function()
          if copyGen == myGen then
            closeCopyBox()
          end
        end)
      else
        copyCloseAt = nowMono() + COPY_POST_CTRLC_DELAY
      end
    end
  end)
  box:SetScript("OnUpdate", function()
    if not copyOpenedAt then return end
    local t = nowMono()
    if (copyCloseAt and t >= copyCloseAt) or (t - copyOpenedAt) >= COPY_AUTOCLOSE_SECONDS then
      closeCopyBox()
    end
  end)

  box:Hide()
  copyBox = box
  return box
end

function addon:EnsureCopyTriggerButton()
  ensureCopyBox()
  if copyTriggerBtn then return copyTriggerBtn end
  local btn = CreateFrame("Button", "ObsidienceBridgeCopyTrigger", UIParent)
  btn:SetSize(1, 1)
  btn:SetPoint("TOP", UIParent, "TOP", 0, -40)
  btn:EnableMouse(false)
  btn:RegisterForClicks("AnyDown", "AnyUp")
  btn:SetScript("OnClick", function()
    local t = nowMono()
    if lastCopyTriggerAt and (t - lastCopyTriggerAt) < COPY_DEBOUNCE_SECONDS then
      return
    end
    lastCopyTriggerAt = t
    addon:OpenCopy()
  end)
  copyTriggerBtn = btn
  return btn
end

function addon:OpenCopy()
  local box = ensureCopyBox()
  local ok, json = pcall(self.BuildLiveContextJson, self)
  if not ok or type(json) ~= "string" then
    json = '{"schema":"obsidience.live-context.v1","error":"build_failed"}'
  end
  local payload = "OBSCTX_START:" .. json .. ":OBSCTX_END"

  copyGen = copyGen + 1
  copyOpenedAt = nowMono()
  copyCloseAt = nil
  copyClosing = false

  box:SetText(payload)
  box:Show()
  box:SetFocus()
  box:HighlightText()
end

local function recordDiagResult(result)
  if type(addon.diag) == "table" then
    addon.diag.lastResult = result
  end
  if type(addon.PersistDiag) == "function" then
    addon:PersistDiag()
  end
end

local function sanitizeOutgoingMessage(raw)
  local s = publicStr(raw)
  if not s then return "" end
  s = s:gsub("[\r\n\t]+", " ")
  s = s:gsub("[%c]", "")
  -- Replace pipe characters so malformed escape sequences can never disconnect the client.
  s = s:gsub("|", "/")
  s = trim(s)
  return truncateUtf8(s, MAX_CHAT_MESSAGE_BYTES)
end

local function resolveChannelSendIndex(rawTarget)
  local cleaned = trim(publicStr(rawTarget) or "")
  if cleaned == "" or cleaned == "-" then
    local idx = publicNum(query(_G.GetChannelName, "General"))
    return (idx and idx >= 1) and idx or 1
  end

  local num = tonumber(cleaned)
  if num and num >= 1 and math.floor(num) == num then
    return num
  end

  local strippedNum = tonumber((cleaned:gsub("^[#/]+", "")))
  if strippedNum and strippedNum >= 1 and math.floor(strippedNum) == strippedNum then
    return strippedNum
  end

  local idx = publicNum(query(_G.GetChannelName, cleaned))
  if idx and idx >= 1 then
    return idx
  end

  local needle = string.lower(cleaned)
  if type(_G.GetChannelList) == "function" then
    local okL, list = pcall(function() return { _G.GetChannelList() } end)
    if okL and type(list) == "table" then
      for i = 1, #list - 1 do
        local cid = publicNum(list[i])
        local cname = nonEmptyStr(list[i + 1])
        if cid and cid >= 1 and cname then
          local lc = string.lower(cname)
          local base = trim(string.match(lc, "^([^%-]+)") or lc)
          if lc == needle or base == needle then
            return cid
          end
        end
      end
    end
  end

  if needle == "general" then
    return 1
  end
  return nil
end

-- Must only be invoked inside a real WoW hardware event (OnEnterPressed / slash command).
function addon:SendRPChat(channel, target, message)
  local chan = string.upper(trim(publicStr(channel) or ""))
  if not ALLOWED_SEND_CHANNELS[chan] then
    recordDiagResult("chat_invalid_channel:" .. chan)
    return false, "invalid_channel"
  end

  local cleanMsg = sanitizeOutgoingMessage(message)
  if cleanMsg == "" then
    recordDiagResult("chat_empty_message")
    return false, "empty_message"
  end

  local resolvedTarget = nil
  local channelIndex = nil
  if chan == "WHISPER" then
    local rawTarget = trim(publicStr(target) or "")
    if rawTarget == "" or rawTarget == "-" or string.lower(rawTarget) == "@target" then
      if not (toBool(query(_G.UnitExists, "target")) and toBool(query(_G.UnitIsPlayer, "target"))) then
        recordDiagResult("chat_no_player_target")
        return false, "no_player_target"
      end
      local tName, tRealm = query(_G.UnitName, "target")
      tName = nonEmptyStr(tName)
      tRealm = nonEmptyStr(tRealm)
      if not tName then
        recordDiagResult("chat_no_player_target")
        return false, "no_player_target"
      end
      resolvedTarget = tRealm and (tName .. "-" .. tRealm) or tName
    else
      resolvedTarget = trim(rawTarget:gsub("|", ""):gsub("[%c]", ""))
      if resolvedTarget == "" then
        recordDiagResult("chat_no_player_target")
        return false, "no_player_target"
      end
    end
  elseif chan == "CHANNEL" then
    channelIndex = resolveChannelSendIndex(target)
    if not channelIndex then
      recordDiagResult("chat_invalid_channel_target:" .. trim(publicStr(target) or ""))
      return false, "invalid_channel_target"
    end
  end

  local sendFn = (_G.C_ChatInfo and type(_G.C_ChatInfo.SendChatMessage) == "function" and _G.C_ChatInfo.SendChatMessage)
    or _G.SendChatMessage
  if type(sendFn) ~= "function" then
    recordDiagResult("chat_api_unavailable")
    return false, "api_unavailable"
  end

  local ok, err
  if chan == "WHISPER" then
    ok, err = pcall(sendFn, cleanMsg, "WHISPER", nil, resolvedTarget)
  elseif chan == "CHANNEL" then
    ok, err = pcall(sendFn, cleanMsg, "CHANNEL", nil, channelIndex)
  else
    ok, err = pcall(sendFn, cleanMsg, chan)
  end

  if not ok then
    recordDiagResult("chat_err:" .. string.sub(tostring(err), 1, 80))
    return false, tostring(err)
  end

  if chan == "WHISPER" and resolvedTarget then
    recordDiagResult("chat:WHISPER:" .. resolvedTarget)
  elseif chan == "CHANNEL" and channelIndex then
    recordDiagResult("chat:CHANNEL:" .. tostring(channelIndex))
  else
    recordDiagResult("chat:" .. chan)
  end
  return true, "ok"
end

-- Must only be invoked inside a real WoW hardware event (OnEnterPressed / slash command).
function addon:DoRPEmote(token, target)
  local rawToken = trim(publicStr(token) or "")
  local upperToken = string.upper((rawToken:gsub("[^%w_]", "")))
  if upperToken == "" then
    recordDiagResult("emote_empty_token")
    return false, "empty_token"
  end

  local rawTarget = trim(publicStr(target) or "")
  local resolvedTarget = nil
  if rawTarget ~= "" and rawTarget ~= "-" and string.lower(rawTarget) ~= "@target" then
    -- Omitting arg 2 lets WoW's DoEmote(token) natively target the player's
    -- current target (identical to /wave), avoiding the Classic/Forever quirk
    -- where passing literal "target" falls back to an untargeted emote.
    local cleaned = trim(rawTarget:gsub("|", ""):gsub("[%c]", ""))
    if cleaned ~= "" then
      resolvedTarget = cleaned
    end
  end

  if type(_G.DoEmote) ~= "function" then
    recordDiagResult("emote_api_unavailable")
    return false, "api_unavailable"
  end

  local ok, err
  if resolvedTarget ~= nil then
    ok, err = pcall(_G.DoEmote, upperToken, resolvedTarget)
  else
    ok, err = pcall(_G.DoEmote, upperToken)
  end

  if not ok then
    recordDiagResult("emote_err:" .. string.sub(tostring(err), 1, 80))
    return false, tostring(err)
  end

  recordDiagResult(resolvedTarget and ("emote:" .. upperToken .. ":" .. resolvedTarget) or ("emote:" .. upperToken))
  return true, "ok"
end

-- Direct hardware-keybind reflex emotes (zero EditBox / zero clipboard).
-- Bound with low priority (false) so any explicit user binding always wins.
local REFLEX_EMOTES = {
  { key = "ALT-SHIFT-F1",  token = "CHEER" },
  { key = "ALT-SHIFT-F2",  token = "WAVE" },
  { key = "ALT-SHIFT-F3",  token = "LAUGH" },
  { key = "ALT-SHIFT-F4",  token = "SALUTE" },
  { key = "ALT-SHIFT-F5",  token = "DANCE" },
  { key = "ALT-SHIFT-F6",  token = "BOW" },
  { key = "ALT-SHIFT-F7",  token = "ROAR" },
  { key = "ALT-SHIFT-F8",  token = "FLEX" },
  { key = "ALT-SHIFT-F9",  token = "RUDE" },
  { key = "ALT-SHIFT-F10", token = "TAUNT" },
  { key = "ALT-SHIFT-1",   token = "POINT" },
  { key = "ALT-SHIFT-2",   token = "CHICKEN" },
  { key = "ALT-SHIFT-3",   token = "CLAP" },
  { key = "ALT-SHIFT-4",   token = "THANK" },
  { key = "ALT-SHIFT-5",   token = "BYE" },
  { key = "ALT-SHIFT-6",   token = "SHRUG" },
  { key = "ALT-SHIFT-7",   token = "KNEEL" },
  { key = "ALT-SHIFT-8",   token = "CACKLE" },
  { key = "ALT-SHIFT-9",   token = "CHARGE" },
  { key = "ALT-SHIFT-0",   token = "VICTORY" },
}
addon.REFLEX_EMOTES = REFLEX_EMOTES
local reflexButtons = {}
local lastReflexAt = 0

function addon:ApplyReflexEmoteBindings(ownerFrame)
  if not ownerFrame or type(_G.SetOverrideBindingClick) ~= "function" then
    return 0
  end
  local bound = 0
  for _, spec in ipairs(REFLEX_EMOTES) do
    local token = spec.token
    local btnName = "ObsidienceReflexEmote_" .. token
    local btn = reflexButtons[token]
    if not btn then
      btn = CreateFrame("Button", btnName, UIParent)
      btn:SetSize(1, 1)
      btn:SetPoint("TOP", UIParent, "TOP", 0, -40)
      btn:EnableMouse(false)
      btn:RegisterForClicks("AnyDown")
      btn:SetScript("OnClick", function()
        local t = nowMono()
        if (t - lastReflexAt) < 0.15 then
          return
        end
        lastReflexAt = t
        -- Omit target arg so DoEmote(token) natively uses current target if
        -- one is selected, or performs an untargeted emote otherwise.
        addon:DoRPEmote(token, nil)
      end)
      reflexButtons[token] = btn
    end
    if pcall(_G.SetOverrideBindingClick, ownerFrame, false, spec.key, btnName, "LeftButton") then
      bound = bound + 1
    end
  end
  return bound
end

local function handleChatEvent(event, arg1, arg2, _, arg4, _, _, _, arg8, arg9, _, _, arg12)
  local channel = CHAT_EVENTS[event]
  if not channel then return end

  local channelIndex, channelName = nil, nil
  if event == "CHAT_MSG_CHANNEL" then
    channelIndex = publicNum(arg8)
    local rawChanName = nonEmptyStr(arg9)
    if not rawChanName then
      local chanStr = nonEmptyStr(arg4)
      if chanStr then
        rawChanName = trim(chanStr:gsub("^%d+%.%s*", ""))
      end
    end
    channelName = (rawChanName and rawChanName ~= "") and rawChanName or nil
    local baseKey = channelName and string.lower(trim(string.match(channelName, "^([^%-]+)") or channelName)) or ""
    if channelIndex ~= 1 and not ALLOWED_PUBLIC_CHANNELS[baseKey] then
      return
    end
  end

  local cleanText = truncateUtf8(stripEscapes(arg1), MAX_STORED_TEXT_BYTES)
  if cleanText == "" then return end

  local isMonster = MONSTER_EVENTS[event] == true
  local selfName = nonEmptyStr(query(_G.UnitName, "player"))
  local selfGuid = nonEmptyStr(query(_G.UnitGUID, "player"))
  local selfRealm = nonEmptyStr(query(_G.GetRealmName))
  local authorName, authorRealm = splitNameRealm(arg2, isMonster)
  local guid = nonEmptyStr(arg12)
  local zone = nonEmptyStr(query(_G.GetRealZoneText)) or nonEmptyStr(query(_G.GetZoneText))
  local matchesSelf = (selfGuid ~= nil and guid ~= nil and guid == selfGuid)
    or (selfName ~= nil and authorName ~= nil and string.lower(authorName) == string.lower(selfName))

  local sender, realm, target, isSelf
  if event == "CHAT_MSG_WHISPER_INFORM" then
    isSelf = true
    sender = selfName or ""
    realm = selfRealm
    if authorName then
      if authorRealm and selfRealm and authorRealm ~= selfRealm then
        target = authorName .. "-" .. authorRealm
      else
        target = authorName
      end
    end
  elseif event == "CHAT_MSG_WHISPER" then
    sender = authorName or ""
    realm = authorRealm
    target = selfName
    isSelf = matchesSelf
  elseif isMonster then
    sender = authorName or ""
    realm = nil
    target = nil
    isSelf = false
  else
    sender = authorName or ""
    realm = authorRealm
    target = nil
    isSelf = matchesSelf
  end

  local classFile, race, sex = nil, nil, nil
  if not isMonster and guid and type(_G.GetPlayerInfoByGUID) == "function" then
    local ok, _, engClass, _, engRace, rawSex = pcall(_G.GetPlayerInfoByGUID, guid)
    if ok then
      classFile = nonEmptyStr(engClass)
      race = nonEmptyStr(engRace)
      local parsedSex = publicNum(rawSex)
      if parsedSex == 2 or parsedSex == 3 then
        sex = parsedSex
      end
    end
  end

  local db = ensureChatDB()
  local seq = (db.chatSeq or 0) + 1
  db.chatSeq = seq

  local chatRp = nil
  if not isMonster and not isSelf and sender ~= "" then
    local fullSender = (not regionalUniqueNamesEnabled() and realm) and (sender .. "-" .. realm) or sender
    local okRp, prof = pcall(collectPlayerRpProfile, fullSender, false)
    if okRp and type(prof) == "table" then
      chatRp = compactChatRp(prof)
    end
  end

  local ts = nowEpoch()
  local log = db.chatLog
  log[#log + 1] = {
    seq = seq,
    ts = ts,
    iso = formatIso(ts),
    channel = channel,
    channelIndex = channelIndex,
    channelName = channelName,
    sender = sender,
    realm = realm,
    guid = guid,
    race = race,
    sex = sex,
    classFile = classFile,
    zone = zone,
    text = cleanText,
    isSelf = isSelf and true or false,
    target = target,
    rp = chatRp,
  }

  while #log > MAX_CHAT_LOG do
    table.remove(log, 1)
  end

  if addon.PushTelemetryChat then
    pcall(addon.PushTelemetryChat, addon, log[#log])
  end
end

-- Real-time silent SAPI5 telemetry push (Obsidience Telemetry voice, volume 0).
-- Defers ordinary state/chat frames while SpokenPlayers is matching an utterance
-- ID or SquanchOn is actively playing native in-game voice audio, while still
-- allowing urgent user/sync events (panel_select, tts_finished, voice_control).
local SAPI_VOICE_NAME = "Obsidience Telemetry"
local SAPI_MAX_QUEUE = 32
local SAPI_CHUNK_LIMIT = 18000
local URGENT_SAPI_KINDS = {
  panel_select = true,
  tts_finished = true,
  voice_control = true,
  combat_start = true,
  spoken_state = true,
  editbox_state = true,
}
local sapiVoiceId = nil
local sapiQueue = {}
local sapiFlushScheduled = false
local sapiFlushGen = 0
local sapiStateTimer = false
local sapiSentCount = 0
local sapiChunkSeq = 0

local function findSapiTelemetryVoice()
  if not (_G.C_VoiceChat and type(_G.C_VoiceChat.GetTtsVoices) == "function") then
    return nil
  end
  local ok, voices = pcall(_G.C_VoiceChat.GetTtsVoices)
  if not ok or type(voices) ~= "table" then return nil end
  for _, v in ipairs(voices) do
    if type(v) == "table" and publicStr(v.name) == SAPI_VOICE_NAME and publicNum(v.voiceID) ~= nil then
      return v.voiceID
    end
  end
  return nil
end

local function hasNativeVoiceReady()
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.HasNativeVoice) == "function" then
    local ok, ready = pcall(sq.HasNativeVoice, sq)
    return ok and ready == true
  end
  return false
end

local function isSpokenPlayersPending()
  local sp = _G.SpokenPlayers
  if type(sp) == "table" and type(sp.Speech) == "table" and type(sp.Speech.pending) == "table" then
    return #sp.Speech.pending > 0
  end
  return false
end

local function isNativeVoiceSpeaking()
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.IsNativeVoiceSpeaking) == "function" then
    local ok, speaking = pcall(sq.IsNativeVoiceSpeaking, sq)
    return ok and speaking == true
  end
  return false
end

local function isNativeVoicePending()
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.IsNativeVoicePending) == "function" then
    local ok, pending = pcall(sq.IsNativeVoicePending, sq)
    return ok and pending == true
  end
  return false
end

local function isVoicePlaybackBusy()
  return isSpokenPlayersPending() or isNativeVoiceSpeaking() or isNativeVoicePending()
end

local flushSapiQueue

local function scheduleSapiFlush(delay)
  if #sapiQueue == 0 then return end
  if _G.C_Timer and type(_G.C_Timer.After) == "function" then
    sapiFlushGen = sapiFlushGen + 1
    local myGen = sapiFlushGen
    sapiFlushScheduled = true
    _G.C_Timer.After(delay or 0, function()
      if myGen ~= sapiFlushGen then return end
      flushSapiQueue()
    end)
  elseif not delay or delay <= 0 then
    flushSapiQueue()
  end
end

local function findFirstUrgentSapiIndex()
  for i = 1, #sapiQueue do
    if URGENT_SAPI_KINDS[sapiQueue[i].kind] then
      return i
    end
  end
  return nil
end

flushSapiQueue = function()
  sapiFlushScheduled = false
  if #sapiQueue == 0 then return end
  if sapiVoiceId == nil then
    sapiVoiceId = findSapiTelemetryVoice()
  end
  if sapiVoiceId == nil or not (_G.C_VoiceChat and type(_G.C_VoiceChat.SpeakText) == "function") then
    -- Voice not installed yet; keep queue bounded without spamming timers.
    while #sapiQueue > 4 do table.remove(sapiQueue, 1) end
    return
  end
  if isSpokenPlayersPending() or isNativeVoicePending() then
    scheduleSapiFlush(0.10)
    return
  end

  local itemIndex = findFirstUrgentSapiIndex()
  if not itemIndex then
    if isVoicePlaybackBusy() then
      scheduleSapiFlush(0.15)
      return
    end
    itemIndex = 1
  end

  local item = table.remove(sapiQueue, itemIndex)
  local payload = item and item.payload
  if type(payload) == "string" and payload ~= "" then
    local ok = pcall(_G.C_VoiceChat.SpeakText, sapiVoiceId, payload, 0, 0, true)
    if ok then
      sapiSentCount = sapiSentCount + 1
    end
  end

  if #sapiQueue > 0 then
    if isVoicePlaybackBusy() and not findFirstUrgentSapiIndex() then
      scheduleSapiFlush(0.15)
    else
      scheduleSapiFlush(0.05)
    end
  end
end

local function enqueueSapiPayload(kind, jsonBody)
  if type(jsonBody) ~= "string" or jsonBody == "" then return false end
  if sapiVoiceId == nil then
    sapiVoiceId = findSapiTelemetryVoice()
  end
  if sapiVoiceId == nil then return false end

  if kind == "state" or kind == "spoken_state" or kind == "editbox_state" then
    -- Coalesce queued state / spoken_state / editbox_state snapshots so only the freshest sends.
    for i = #sapiQueue, 1, -1 do
      if sapiQueue[i].kind == kind then
        table.remove(sapiQueue, i)
      end
    end
  end

  if #jsonBody <= SAPI_CHUNK_LIMIT then
    sapiQueue[#sapiQueue + 1] = { kind = kind, payload = "OBSTEL:1:" .. jsonBody }
  else
    sapiChunkSeq = sapiChunkSeq + 1
    local id = tostring(sapiChunkSeq)
    local total = math.ceil(#jsonBody / SAPI_CHUNK_LIMIT)
    for part = 1, total do
      local slice = string.sub(jsonBody, (part - 1) * SAPI_CHUNK_LIMIT + 1, part * SAPI_CHUNK_LIMIT)
      sapiQueue[#sapiQueue + 1] = {
        kind = kind,
        payload = "OBSTEL:" .. id .. ":" .. tostring(part) .. "/" .. tostring(total) .. ":" .. slice,
      }
    end
  end

  while #sapiQueue > SAPI_MAX_QUEUE do
    table.remove(sapiQueue, 1)
  end

  if not sapiFlushScheduled or URGENT_SAPI_KINDS[kind] then
    if _G.C_Timer and type(_G.C_Timer.After) == "function" then
      scheduleSapiFlush(URGENT_SAPI_KINDS[kind] and 0 or 0.02)
    else
      flushSapiQueue()
    end
  end
  return true
end

function addon:PushTelemetryChat(entry)
  if type(entry) ~= "table" then return false end
  local ok, encoded = pcall(encodeJson, {
    kind = "chat",
    player = collectPlayerLive(),
    entry = entry,
  })
  if not ok or type(encoded) ~= "string" then return false end
  return enqueueSapiPayload("chat", encoded)
end

function addon:PushTelemetryEvent(kind, fields)
  local eventKind = trim(publicStr(kind) or "")
  if eventKind == "" then return false end
  local payload = {}
  if type(fields) == "table" then
    for k, v in pairs(fields) do
      if type(k) == "string" and not isSecret(k) and v ~= nil and not isSecret(v) then
        payload[k] = v
      end
    end
  end
  payload.kind = eventKind
  if payload.ts == nil then
    payload.ts = nowEpoch()
  end
  local ok, encoded = pcall(encodeJson, payload)
  if not ok or type(encoded) ~= "string" then return false end
  return enqueueSapiPayload(eventKind, encoded)
end

function addon:PushTelemetryState()
  local ok, ctxJson = pcall(self.BuildLiveContextJson, self)
  if not ok or type(ctxJson) ~= "string" then return false end
  local nativeReady = hasNativeVoiceReady() and "true" or "false"
  return enqueueSapiPayload("state", '{"kind":"state","nativeVoiceReady":' .. nativeReady .. ',"context":' .. ctxJson .. '}')
end

function addon:ScheduleTelemetryState(delay)
  if sapiStateTimer then return end
  if _G.C_Timer and type(_G.C_Timer.After) == "function" then
    sapiStateTimer = true
    _G.C_Timer.After(delay or 0.15, function()
      sapiStateTimer = false
      pcall(addon.PushTelemetryState, addon)
    end)
  else
    pcall(self.PushTelemetryState, self)
  end
end

function addon:IsTelemetryVoiceId(vid)
  return sapiVoiceId ~= nil and vid == sapiVoiceId
end

function addon:SendSpatialPacket(tbl)
  if type(tbl) ~= "table" then return false end
  if tbl.op == "pose" and isVoicePlaybackBusy() then
    return false
  end
  if tbl.op == "speak" and isNativeVoicePending() then
    return false
  end
  if sapiVoiceId == nil then
    if tbl.op == "pose" then
      return false
    end
    sapiVoiceId = findSapiTelemetryVoice()
  end
  if sapiVoiceId == nil or not (_G.C_VoiceChat and type(_G.C_VoiceChat.SpeakText) == "function") then
    return false
  end
  local okEnc, encoded = pcall(encodeJson, tbl)
  if not okEnc or type(encoded) ~= "string" or encoded == "" then
    return false
  end
  local ok = pcall(_G.C_VoiceChat.SpeakText, sapiVoiceId, "OBSPOS:" .. encoded, 0, 0, true)
  return ok == true
end

function addon:GetTelemetryStatus()
  if sapiVoiceId == nil then
    sapiVoiceId = findSapiTelemetryVoice()
  end
  return {
    voiceId = sapiVoiceId,
    nativeVoiceReady = hasNativeVoiceReady(),
    sent = sapiSentCount,
    queued = #sapiQueue,
  }
end

-- Lightweight milestone game_event hooks (non-urgent SAPI5 queue, so active
-- WoW TTS playback is never interrupted).
local QUEST_SCAN_DEBOUNCE_SECONDS = 2.5
local QUEST_SEED_GRACE_SECONDS = 4.0
local LOW_HP_NOTIFY_PCT = 35.0
local lastTalentPoints = nil
local wasDead = false
local petWasAlive = false
local petDeadReported = false
local lastPetName = nil
local inCombatFlag = false
local lowHpPushedInCombat = false
local completedQuests = {}
local completedQuestsSeeded = false
local questSeedGraceUntil = 0
local questScanScheduled = false

local function currentZoneText()
  return nonEmptyStr(query(_G.GetRealZoneText)) or nonEmptyStr(query(_G.GetZoneText))
end

local function checkPetDeathState(seedOnly)
  local exists = toBool(query(_G.UnitExists, "pet"))
  if not exists then
    petWasAlive = false
    return
  end
  local pname = nonEmptyStr(query(_G.UnitName, "pet"))
  if pname then
    lastPetName = pname
  end
  local hp = publicNum(query(_G.UnitHealth, "pet"))
  local isPetDead = toBool(query(_G.UnitIsDeadOrGhost, "pet")) or (hp ~= nil and hp <= 0)
  if isPetDead then
    if not seedOnly and petWasAlive and not petDeadReported and not toBool(query(_G.UnitIsDeadOrGhost, "player")) then
      petDeadReported = true
      petWasAlive = false
      addon:PushTelemetryEvent("game_event", {
        event = "pet_dead",
        petName = lastPetName or "Squanchy",
        zone = currentZoneText(),
        inCombat = inCombatFlag == true,
      })
      addon:ScheduleTelemetryState(0.2)
    else
      petWasAlive = false
      if seedOnly then
        petDeadReported = true
      end
    end
  else
    petWasAlive = true
    petDeadReported = false
  end
end

local function scheduleExportSafe(reason)
  if type(addon.ScheduleExport) == "function" then
    pcall(addon.ScheduleExport, addon, reason)
  end
end

local function readUnspentTalentPoints()
  local pts = publicNum(query(_G.UnitCharacterPoints, "player"))
  if pts ~= nil then
    return pts
  end
  pts = publicNum(query(_G.GetUnspentTalentPoints))
  if pts ~= nil then
    return pts
  end
  local traits = _G.C_Traits
  if type(traits) == "table"
      and type(traits.GetConfigIDBySystemID) == "function"
      and type(traits.GetConfigInfo) == "function"
      and type(traits.GetTreeCurrencyInfo) == "function" then
    local cfgId = publicNum(query(traits.GetConfigIDBySystemID, 1))
    if cfgId and cfgId > 0 then
      local cfgInfo = query(traits.GetConfigInfo, cfgId)
      if type(cfgInfo) == "table" and type(cfgInfo.treeIDs) == "table" then
        local total = 0
        for _, treeId in ipairs(cfgInfo.treeIDs) do
          local tid = publicNum(treeId)
          if tid then
            local currencies = query(traits.GetTreeCurrencyInfo, cfgId, tid, false)
            if type(currencies) == "table" then
              for _, cur in ipairs(currencies) do
                if type(cur) == "table" then
                  local q = publicNum(cur.quantity)
                  if q and q > 0 then
                    total = total + q
                  end
                end
              end
            end
          end
        end
        return total
      end
    end
  end
  return nil
end

local function scanActiveQuests()
  local found = {}
  local qLog = _G.C_QuestLog
  if qLog and type(qLog.GetNumQuestLogEntries) == "function" and type(qLog.GetInfo) == "function" then
    local numEntries = publicNum(query(qLog.GetNumQuestLogEntries)) or 0
    for i = 1, numEntries do
      local info = query(qLog.GetInfo, i)
      if type(info) == "table" and not info.isHeader and not info.isHidden then
        local qid = publicNum(info.questID)
        if qid and qid > 0 then
          local isComplete = nil
          if type(qLog.IsComplete) == "function" then
            isComplete = publicBool(query(qLog.IsComplete, qid))
          end
          if isComplete == nil then
            isComplete = publicBool(info.isComplete) or false
          end
          found[#found + 1] = {
            questId = qid,
            title = nonEmptyStr(info.title) or ("Quest #" .. tostring(qid)),
            isComplete = isComplete == true,
          }
        end
      end
    end
    return found
  end

  if type(_G.GetNumQuestLogEntries) == "function" and type(_G.GetQuestLogTitle) == "function" then
    local numEntries = publicNum(query(_G.GetNumQuestLogEntries)) or 0
    for i = 1, numEntries do
      local title, _, _, isHeader, _, isComplete, _, questId = query(_G.GetQuestLogTitle, i)
      if not (isHeader == true or isHeader == 1) then
        local qid = publicNum(questId)
        local cleanTitle = nonEmptyStr(title)
        if qid and qid > 0 and cleanTitle then
          found[#found + 1] = {
            questId = qid,
            title = cleanTitle,
            isComplete = (isComplete == 1 or isComplete == true) and true or false,
          }
        end
      end
    end
  end
  return found
end

local function checkQuestCompletions(seedOnly)
  local quests = scanActiveQuests()
  local inGrace = (not completedQuestsSeeded) or (nowMono() < questSeedGraceUntil)
  local suppressEmit = seedOnly or inGrace
  local activeMap = {}
  local newlyReady = {}

  for _, q in ipairs(quests) do
    activeMap[q.questId] = true
    if q.isComplete then
      if not completedQuests[q.questId] then
        completedQuests[q.questId] = true
        if not suppressEmit then
          newlyReady[#newlyReady + 1] = q
        end
      end
    else
      completedQuests[q.questId] = nil
    end
  end

  for qid in pairs(completedQuests) do
    if not activeMap[qid] then
      completedQuests[qid] = nil
    end
  end

  if #quests > 0 or seedOnly then
    completedQuestsSeeded = true
  end
  if suppressEmit or #newlyReady == 0 then
    return
  end

  local zone = currentZoneText()
  for _, q in ipairs(newlyReady) do
    addon:PushTelemetryEvent("game_event", {
      event = "quest_ready",
      questId = q.questId,
      title = truncateUtf8(stripEscapes(q.title), 140),
      zone = zone,
    })
  end
  scheduleExportSafe("quest_ready")
end

local function scheduleQuestCompletionScan()
  if questScanScheduled then return end
  if _G.C_Timer and type(_G.C_Timer.After) == "function" then
    questScanScheduled = true
    _G.C_Timer.After(QUEST_SCAN_DEBOUNCE_SECONDS, function()
      questScanScheduled = false
      pcall(checkQuestCompletions, false)
      addon:ScheduleTelemetryState(0.4)
    end)
  else
    pcall(checkQuestCompletions, false)
    addon:ScheduleTelemetryState(0.4)
  end
end

local function handleLootMessage(rawMsg)
  local msg = publicStr(rawMsg)
  if not msg or string.sub(msg, 1, 17) ~= "You receive loot:" then
    return
  end
  local lowerMsg = string.lower(msg)
  local quality = nil
  if string.find(lowerMsg, "|cffa335ee", 1, true) then
    quality = "epic"
  elseif string.find(lowerMsg, "|cff0070dd", 1, true) then
    quality = "rare"
  elseif string.find(lowerMsg, "|cff1eff00", 1, true) then
    quality = "uncommon"
  end
  if not quality then return end

  local rawLabel = string.match(msg, "|H.-|h%[(.-)%]|h") or string.match(msg, "%[(.-)%]")
  local cleanItem = truncateUtf8(stripEscapes(rawLabel or string.sub(msg, 18)), 120)
  if cleanItem == "" then return end

  addon:PushTelemetryEvent("game_event", {
    event = "loot_upgrade",
    item = cleanItem,
    quality = quality,
    zone = currentZoneText(),
  })
  scheduleExportSafe("loot")
end

local function handleMilestoneEvent(event, arg1, arg2, arg3)
  if event == "PLAYER_LEVEL_UP" then
    local lvl = publicNum(arg1) or publicNum(query(_G.UnitLevel, "player"))
    addon:PushTelemetryEvent("game_event", {
      event = "level_up",
      level = lvl,
      zone = currentZoneText(),
    })
    scheduleExportSafe("level_up")
    addon:ScheduleTelemetryState(0.5)
    return true
  elseif event == "QUEST_TURNED_IN" then
    local qid = publicNum(arg1)
    if qid then
      completedQuests[qid] = nil
    end
    addon:PushTelemetryEvent("game_event", {
      event = "quest_turned_in",
      questId = qid,
      xpReward = publicNum(arg2),
      moneyReward = publicNum(arg3),
      zone = currentZoneText(),
    })
    scheduleExportSafe("quest_turned_in")
    addon:ScheduleTelemetryState(0.6)
    return true
  elseif event == "CHARACTER_POINTS_CHANGED" then
    local pts = readUnspentTalentPoints()
    if pts ~= nil then
      if lastTalentPoints ~= nil and pts > lastTalentPoints and pts > 0 then
        addon:PushTelemetryEvent("game_event", {
          event = "talent_point",
          points = pts,
          level = publicNum(query(_G.UnitLevel, "player")),
          zone = currentZoneText(),
        })
        scheduleExportSafe("talent_point")
      end
      lastTalentPoints = pts
    end
    return true
  elseif event == "PLAYER_DEAD" then
    wasDead = true
    addon:PushTelemetryEvent("game_event", {
      event = "player_dead",
      zone = currentZoneText(),
    })
    return true
  elseif event == "PLAYER_UNGHOST" or event == "PLAYER_ALIVE" then
    if wasDead and not toBool(query(_G.UnitIsDeadOrGhost, "player")) then
      wasDead = false
      addon:PushTelemetryEvent("game_event", {
        event = "player_resurrected",
        zone = currentZoneText(),
      })
      addon:ScheduleTelemetryState(0.25)
    end
    return true
  elseif event == "CHAT_MSG_LOOT" then
    handleLootMessage(arg1)
    return true
  elseif event == "UNIT_QUEST_LOG_CHANGED" then
    local unit = publicStr(arg1)
    if unit == nil or unit == "player" then
      scheduleQuestCompletionScan()
    end
    return true
  elseif event == "QUEST_WATCH_UPDATE" or event == "QUEST_LOG_UPDATE" then
    scheduleQuestCompletionScan()
    return true
  elseif event == "QUEST_ACCEPTED" then
    scheduleQuestCompletionScan()
    addon:ScheduleTelemetryState(0.4)
    return true
  elseif event == "QUEST_REMOVED" then
    local qid = publicNum(arg1)
    if qid then
      completedQuests[qid] = nil
    end
    scheduleQuestCompletionScan()
    addon:ScheduleTelemetryState(0.4)
    return true
  elseif event == "PLAYER_REGEN_DISABLED" then
    inCombatFlag = true
    lowHpPushedInCombat = false
    addon:PushTelemetryEvent("combat_start", { inCombat = true })
    addon:ScheduleTelemetryState(0.15)
    return true
  elseif event == "PLAYER_REGEN_ENABLED" then
    inCombatFlag = false
    lowHpPushedInCombat = false
    addon:ScheduleTelemetryState(0.15)
    return true
  elseif event == "UNIT_PET" then
    local unit = publicStr(arg1)
    if unit == nil or unit == "player" then
      checkPetDeathState(false)
    end
    return true
  elseif event == "UNIT_HEALTH" then
    local unit = publicStr(arg1)
    if unit == "pet" then
      checkPetDeathState(false)
    elseif inCombatFlag and not lowHpPushedInCombat and unit == "player" then
      local hp = publicNum(query(_G.UnitHealth, "player"))
      local hpMax = publicNum(query(_G.UnitHealthMax, "player"))
      if hp and hpMax and hpMax > 0 and ((hp / hpMax) * 100) < LOW_HP_NOTIFY_PCT then
        lowHpPushedInCombat = true
        addon:ScheduleTelemetryState(0.15)
      end
    end
    return true
  end
  return false
end

local chatFrame = CreateFrame("Frame", "ObsidienceChatEventFrame")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_ENTERING_WORLD")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_LOGOUT")
pcall(chatFrame.RegisterEvent, chatFrame, "VOICE_CHAT_TTS_VOICES_UPDATE")
pcall(chatFrame.RegisterEvent, chatFrame, "VOICE_CHAT_TTS_PLAYBACK_FINISHED")
pcall(chatFrame.RegisterEvent, chatFrame, "VOICE_CHAT_TTS_PLAYBACK_FAILED")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_TARGET_CHANGED")
pcall(chatFrame.RegisterEvent, chatFrame, "GROUP_ROSTER_UPDATE")
pcall(chatFrame.RegisterEvent, chatFrame, "ZONE_CHANGED_NEW_AREA")
pcall(chatFrame.RegisterEvent, chatFrame, "ZONE_CHANGED")
pcall(chatFrame.RegisterEvent, chatFrame, "ZONE_CHANGED_INDOORS")
pcall(chatFrame.RegisterEvent, chatFrame, "USER_WAYPOINT_UPDATED")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_LEVEL_UP")
pcall(chatFrame.RegisterEvent, chatFrame, "QUEST_TURNED_IN")
pcall(chatFrame.RegisterEvent, chatFrame, "CHARACTER_POINTS_CHANGED")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_DEAD")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_UNGHOST")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_ALIVE")
pcall(chatFrame.RegisterEvent, chatFrame, "CHAT_MSG_LOOT")
pcall(chatFrame.RegisterEvent, chatFrame, "UNIT_QUEST_LOG_CHANGED")
pcall(chatFrame.RegisterEvent, chatFrame, "QUEST_WATCH_UPDATE")
pcall(chatFrame.RegisterEvent, chatFrame, "QUEST_LOG_UPDATE")
pcall(chatFrame.RegisterEvent, chatFrame, "QUEST_ACCEPTED")
pcall(chatFrame.RegisterEvent, chatFrame, "QUEST_REMOVED")
pcall(chatFrame.RegisterEvent, chatFrame, "SKILL_LINES_CHANGED")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_REGEN_DISABLED")
pcall(chatFrame.RegisterEvent, chatFrame, "PLAYER_REGEN_ENABLED")
pcall(chatFrame.RegisterEvent, chatFrame, "UNIT_PET")
pcall(chatFrame.RegisterEvent, chatFrame, "UNIT_HEALTH")
for evt in pairs(CHAT_EVENTS) do
  pcall(chatFrame.RegisterEvent, chatFrame, evt)
end

local spokenHooked = false
local lastSpokenSpeaking = false
local rpCallbackHooked = false
local lastRpPushAt = 0
local hookedEditBoxes = {}
local openEditBoxes = {}
local lastSentEditBoxOpen = nil
local editBoxGlobalHooksDone = false

local function isObsidienceBridgeEditBox(editBox)
  if not editBox then return true end
  if editBox == copyBox or editBox == _G.ObsidienceBridgeCopyBox or editBox == _G.ObsidienceBridgePasteBox then
    return true
  end
  if type(editBox.GetName) == "function" then
    local ok, name = pcall(editBox.GetName, editBox)
    if ok and (name == "ObsidienceBridgeCopyBox" or name == "ObsidienceBridgePasteBox") then
      return true
    end
  end
  return false
end

local function syncEditBoxState(forceSend)
  local isOpen = next(openEditBoxes) ~= nil
  if forceSend or isOpen ~= lastSentEditBoxOpen then
    local sent = addon:PushTelemetryEvent("editbox_state", { open = isOpen })
    if sent then
      lastSentEditBoxOpen = isOpen
    end
  end
end

local function hookOneChatEditBoxState(editBox)
  if type(editBox) ~= "table" or hookedEditBoxes[editBox] or isObsidienceBridgeEditBox(editBox) then
    return
  end
  if type(editBox.HookScript) ~= "function" then
    return
  end
  local okFocus = pcall(editBox.HookScript, editBox, "OnEditFocusGained", function(self)
    openEditBoxes[self] = true
    syncEditBoxState(false)
  end)
  pcall(editBox.HookScript, editBox, "OnEditFocusLost", function(self)
    openEditBoxes[self] = nil
    syncEditBoxState(false)
  end)
  pcall(editBox.HookScript, editBox, "OnHide", function(self)
    if openEditBoxes[self] then
      openEditBoxes[self] = nil
      syncEditBoxState(false)
    end
  end)
  if okFocus then
    hookedEditBoxes[editBox] = true
  end
end

local function ensureChatEditBoxStateHooks()
  for i = 1, 10 do
    hookOneChatEditBoxState(_G["ChatFrame" .. i .. "EditBox"])
  end
  local defFrame = _G.DEFAULT_CHAT_FRAME
  if type(defFrame) == "table" and defFrame.editBox then
    hookOneChatEditBoxState(defFrame.editBox)
  end
  if not editBoxGlobalHooksDone and type(_G.hooksecurefunc) == "function" then
    local okAny = false
    if type(_G.ChatEdit_ActivateChat) == "function" then
      local ok = pcall(_G.hooksecurefunc, "ChatEdit_ActivateChat", function(editBox)
        hookOneChatEditBoxState(editBox)
      end)
      if ok then okAny = true end
    end
    if type(_G.ChatEdit_DeactivateChat) == "function" then
      local ok = pcall(_G.hooksecurefunc, "ChatEdit_DeactivateChat", function(editBox)
        if editBox then
          openEditBoxes[editBox] = nil
        else
          for k in pairs(openEditBoxes) do
            openEditBoxes[k] = nil
          end
        end
        syncEditBoxState(false)
      end)
      if ok then okAny = true end
    end
    if okAny then
      editBoxGlobalHooksDone = true
    end
  end
end

local function ensureRpCallbackHook()
  if rpCallbackHooked then return end
  local sq = _G.SquanchOn
  if type(sq) == "table" and type(sq.RegisterRoleplayCallback) == "function" then
    local ok = pcall(sq.RegisterRoleplayCallback, sq, function(kind, prof)
      if kind ~= "profile_received" or type(prof) ~= "table" then return end
      local profFull = nonEmptyStr(prof.fullName)
      local profShort = nonEmptyStr(prof.shortName)
      if not (profFull or profShort) then return end
      local profCanonFull, profCanonShort = canonicalPlayerName(profFull or profShort)
      local profFullLower = (profCanonFull or profFull) and string.lower(profCanonFull or profFull) or nil
      local profShortLower = (profCanonShort or profShort) and string.lower(profCanonShort or profShort) or nil

      local matched = false
      if toBool(query(_G.UnitExists, "target")) and toBool(query(_G.UnitIsPlayer, "target")) then
        local tFull, tShort = canonicalPlayerName("target")
        if (tFull and profFullLower and string.lower(tFull) == profFullLower)
            or (tShort and profShortLower and string.lower(tShort) == profShortLower) then
          matched = true
        end
      end

      local db = ensureChatDB()
      local log = db.chatLog
      if type(log) == "table" and #log > 0 then
        local cutoff = nowEpoch() - 600
        local compact = nil
        local regional = regionalUniqueNamesEnabled()
        local startIdx = math.max(1, #log - 24)
        for i = #log, startIdx, -1 do
          local e = log[i]
          if type(e) == "table" and e.isSelf ~= true and not MONSTER_CHANNELS[e.channel] then
            local eTs = publicNum(e.ts)
            if not eTs or eTs >= cutoff then
              local sName = nonEmptyStr(e.sender)
              if sName then
                local sRealm = nonEmptyStr(e.realm)
                local candidate = (not regional and sRealm) and (sName .. "-" .. sRealm) or sName
                local eFull, eShort = canonicalPlayerName(candidate)
                if (eFull and profFullLower and string.lower(eFull) == profFullLower)
                    or (eShort and profShortLower and string.lower(eShort) == profShortLower) then
                  matched = true
                  if compact == nil then
                    compact = compactChatRp(prof) or false
                  end
                  if compact then
                    e.rp = compact
                  end
                end
              end
            end
          end
        end
      end

      if matched and not sapiStateTimer then
        local now = nowMono()
        local delay = ((now - lastRpPushAt) < 0.5) and 0.5 or 0.25
        lastRpPushAt = now
        addon:ScheduleTelemetryState(delay)
      end
    end)
    if ok then
      rpCallbackHooked = true
    end
  end
end

local function ensureSpokenCallbackHook()
  if spokenHooked then return end
  local spoken = _G.Spoken
  if type(spoken) == "table" and type(spoken.RegisterCallback) == "function" then
    local function syncSpokenState()
      local active = collectSpokenSpeakingLive()
      if active ~= lastSpokenSpeaking then
        lastSpokenSpeaking = active
        addon:PushTelemetryEvent("spoken_state", { speaking = active })
      end
    end
    local hookedAny = false
    for _, evtName in ipairs({ "CLIP_QUEUED", "CLIP_STARTED", "AUDIO_CHANGED", "QUEUE_EMPTY" }) do
      local ok = pcall(spoken.RegisterCallback, spoken, evtName, syncSpokenState)
      if ok then
        hookedAny = true
      end
    end
    if hookedAny then
      spokenHooked = true
      lastSpokenSpeaking = collectSpokenSpeakingLive()
      addon:PushTelemetryEvent("spoken_state", { speaking = lastSpokenSpeaking })
    end
  end
end

chatFrame:SetScript("OnEvent", function(_, event, ...)
  if event == "PLAYER_ENTERING_WORLD" then
    local db = ensureChatDB()
    if db.enableChatLog ~= false and type(_G.LoggingChat) == "function" then
      pcall(_G.LoggingChat, true)
    end
    sapiVoiceId = findSapiTelemetryVoice()
    inCombatFlag = toBool(query(_G.InCombatLockdown)) or toBool(query(_G.UnitAffectingCombat, "player"))
    lowHpPushedInCombat = false
    wasDead = toBool(query(_G.UnitIsDeadOrGhost, "player"))
    checkPetDeathState(true)
    ensureSpokenCallbackHook()
    ensureRpCallbackHook()
    ensureChatEditBoxStateHooks()
    for k in pairs(openEditBoxes) do
      openEditBoxes[k] = nil
    end
    lastSentEditBoxOpen = nil
    syncEditBoxState(true)
    if lastTalentPoints == nil then
      lastTalentPoints = readUnspentTalentPoints() or 0
    end
    if not completedQuestsSeeded then
      questSeedGraceUntil = nowMono() + QUEST_SEED_GRACE_SECONDS
      pcall(checkQuestCompletions, true)
    end
    addon:ScheduleTelemetryState(1.0)
    if _G.C_Timer and type(_G.C_Timer.After) == "function" then
      _G.C_Timer.After(4.0, function()
        ensureSpokenCallbackHook()
        ensureRpCallbackHook()
        ensureChatEditBoxStateHooks()
        if lastSentEditBoxOpen == nil then
          syncEditBoxState(true)
        end
        addon:ScheduleTelemetryState(0.1)
      end)
    end
    return
  elseif event == "PLAYER_LOGOUT" then
    local wasOpen = (next(openEditBoxes) ~= nil) or (lastSentEditBoxOpen == true)
    for k in pairs(openEditBoxes) do
      openEditBoxes[k] = nil
    end
    if wasOpen then
      lastSentEditBoxOpen = false
      addon:PushTelemetryEvent("editbox_state", { open = false })
      flushSapiQueue()
    end
    return
  elseif event == "SKILL_LINES_CHANGED" then
    addon:ScheduleTelemetryState(1.5)
    return
  elseif event == "VOICE_CHAT_TTS_VOICES_UPDATE" then
    sapiVoiceId = findSapiTelemetryVoice()
    if sapiVoiceId ~= nil then
      if lastSentEditBoxOpen == nil then
        syncEditBoxState(true)
      end
      addon:ScheduleTelemetryState(0.5)
    end
    return
  elseif event == "VOICE_CHAT_TTS_PLAYBACK_FINISHED" or event == "VOICE_CHAT_TTS_PLAYBACK_FAILED" then
    if #sapiQueue > 0 then
      scheduleSapiFlush(0)
    end
    return
  elseif event == "PLAYER_TARGET_CHANGED" or event == "GROUP_ROSTER_UPDATE"
      or event == "ZONE_CHANGED_NEW_AREA" or event == "ZONE_CHANGED"
      or event == "ZONE_CHANGED_INDOORS" or event == "USER_WAYPOINT_UPDATED" then
    addon:ScheduleTelemetryState(0.15)
    return
  end
  local ok, handled = pcall(handleMilestoneEvent, event, ...)
  if ok and handled then
    return
  end
  pcall(handleChatEvent, event, ...)
end)
