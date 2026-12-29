-- Obsidience WoW Companion: combat-safe, secret-value-guarded character and
-- game-state exporter writing structured snapshots into ObsidienceDB.

local addonName, addon = ...
addon = addon or _G.ObsidienceBridge or {}
_G.ObsidienceBridge = addon

local SCHEMA_VERSION = 1
local MIN_EXPORT_INTERVAL = 2.5
local MAX_QUESTS = 60
local MAX_BAG_ITEMS = 200
local MAX_REPUTATIONS = 100
local MAX_SPELLS = 160

local EQUIP_SLOTS = {
  { 1, "Head" },
  { 2, "Neck" },
  { 3, "Shoulder" },
  { 4, "Shirt" },
  { 5, "Chest" },
  { 6, "Waist" },
  { 7, "Legs" },
  { 8, "Feet" },
  { 9, "Wrist" },
  { 10, "Hands" },
  { 11, "Finger0" },
  { 12, "Finger1" },
  { 13, "Trinket0" },
  { 14, "Trinket1" },
  { 15, "Back" },
  { 16, "MainHand" },
  { 17, "SecondaryHand" },
  { 18, "Ranged" },
  { 19, "Tabard" },
}

local ATTR_MAP = {
  { 1, "strength" },
  { 2, "agility" },
  { 3, "stamina" },
  { 4, "intellect" },
  { 5, "spirit" },
}

local SPELL_SCHOOLS = {
  { 2, "holy" },
  { 3, "fire" },
  { 4, "nature" },
  { 5, "frost" },
  { 6, "shadow" },
  { 7, "arcane" },
}

local RESISTANCE_SCHOOLS = {
  { 2, "fire" },
  { 3, "nature" },
  { 4, "frost" },
  { 5, "shadow" },
  { 6, "arcane" },
}

local STANDING_LABELS = {
  [1] = "Hated",
  [2] = "Hostile",
  [3] = "Unfriendly",
  [4] = "Neutral",
  [5] = "Friendly",
  [6] = "Honored",
  [7] = "Revered",
  [8] = "Exalted",
}

local HAPPINESS_LABELS = {
  [1] = "Unhappy",
  [2] = "Content",
  [3] = "Happy",
}

local SEX_LABELS = {
  [1] = "Neutral",
  [2] = "Male",
  [3] = "Female",
}

local function isSecret(v)
  return _G.issecretvalue and _G.issecretvalue(v) or false
end

local function public(v)
  if v == nil or isSecret(v) then return nil end
  return v
end

local function publicStr(v)
  if type(v) ~= "string" or isSecret(v) then return nil end
  return v
end

local function publicNum(v)
  if type(v) ~= "number" or isSecret(v) then return nil end
  if v ~= v or v == math.huge or v == -math.huge then return nil end
  return v
end

local function publicBool(v)
  if type(v) ~= "boolean" or isSecret(v) then return nil end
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

local function round(v, places)
  local n = publicNum(v)
  if not n then return nil end
  local mult = 10 ^ (places or 1)
  if n >= 0 then
    return math.floor(n * mult + 0.5) / mult
  end
  return math.ceil(n * mult - 0.5) / mult
end

local function nonEmptyStr(v)
  local s = publicStr(v)
  if s and s ~= "" then return s end
  return nil
end

local function getItemInfoSafe(itemRef)
  local fn = (_G.C_Item and _G.C_Item.GetItemInfo) or _G.GetItemInfo
  if not fn then return nil end
  return query(fn, itemRef)
end

local function getItemInfoInstantSafe(itemRef)
  local fn = (_G.C_Item and _G.C_Item.GetItemInfoInstant) or _G.GetItemInfoInstant
  if not fn then return nil end
  return query(fn, itemRef)
end

local function parseEnchantId(link)
  local s = publicStr(link)
  if not s then return nil end
  local ench = string.match(s, "item:%d+:(%d+):")
  local id = ench and tonumber(ench) or nil
  if id and id > 0 then return id end
  return nil
end

local function parseLinkName(link)
  local s = publicStr(link)
  if not s then return nil end
  return nonEmptyStr(string.match(s, "%[(.-)%]"))
end

local function collectIdentity(now, iso, reason)
  local name = nonEmptyStr(query(_G.UnitName, "player"))
  if not name then return nil, nil end
  local realm = nonEmptyStr(query(_G.GetRealmName)) or "Unknown"
  local charKey = realm .. "-" .. name
  local fullName = name .. "-" .. realm

  local factionEn, factionLoc = query(_G.UnitFactionGroup, "player")
  local race, raceFile = query(_G.UnitRace, "player")
  local className, classFile = query(_G.UnitClass, "player")
  local level = publicNum(query(_G.UnitLevel, "player"))
  local xp = publicNum(query(_G.UnitXP, "player"))
  local xpMax = publicNum(query(_G.UnitXPMax, "player"))
  local xpPct = (xp and xpMax and xpMax > 0) and round((xp / xpMax) * 100, 1) or nil
  local restedXp = publicNum(query(_G.GetXPExhaustion)) or 0
  local guild, guildRank = query(_G.GetGuildInfo, "player")
  local sexCode = publicNum(query(_G.UnitSex, "player"))
  local guid = nonEmptyStr(query(_G.UnitGUID, "player"))
  local clientVer, clientBuild, _, interfaceVer = query(_G.GetBuildInfo)

  local identity = {
    name = name,
    realm = realm,
    fullName = fullName,
    faction = nonEmptyStr(factionEn) or nonEmptyStr(factionLoc),
    race = nonEmptyStr(race),
    raceFile = nonEmptyStr(raceFile),
    class = nonEmptyStr(className),
    classFile = nonEmptyStr(classFile),
    level = level,
    xp = xp,
    xpMax = xpMax,
    xpPct = xpPct,
    restedXp = restedXp,
    guild = nonEmptyStr(guild),
    guildRank = nonEmptyStr(guildRank),
    sex = (sexCode and SEX_LABELS[sexCode]) or nil,
    guid = guid,
    clientVersion = nonEmptyStr(clientVer),
    clientBuild = nonEmptyStr(clientBuild),
    interfaceVersion = publicNum(interfaceVer),
    edition = "forever",
    exportedAt = now,
    exportedIso = iso,
    reason = tostring(reason or "event"),
  }
  return charKey, identity
end

local function collectLocation()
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

  local activeWaypoint = nil
  if mapApi and mapApi.HasUserWaypoint and mapApi.GetUserWaypoint and query(mapApi.HasUserWaypoint) == true then
    local wp = query(mapApi.GetUserWaypoint)
    if type(wp) == "table" then
      local wpMap = publicNum(wp.uiMapID)
      local wpX, wpY = nil, nil
      if type(wp.position) == "table" then
        if type(wp.position.GetXY) == "function" then
          wpX, wpY = query(wp.position.GetXY, wp.position)
        else
          wpX, wpY = publicNum(wp.position.x), publicNum(wp.position.y)
        end
      end
      if wpMap and publicNum(wpX) and publicNum(wpY) then
        activeWaypoint = {
          uiMapId = wpMap,
          x = round(wpX * 100, 1),
          y = round(wpY * 100, 1),
        }
      end
    end
  end

  local instName, instType = query(_G.GetInstanceInfo)
  return {
    zone = nonEmptyStr(query(_G.GetRealZoneText)) or nonEmptyStr(query(_G.GetZoneText)),
    subzone = nonEmptyStr(query(_G.GetSubZoneText)),
    minimapZone = nonEmptyStr(query(_G.GetMinimapZoneText)),
    uiMapId = uiMapId,
    x = x,
    y = y,
    instanceName = nonEmptyStr(instName),
    instanceType = nonEmptyStr(instType),
    bindLocation = nonEmptyStr(query(_G.GetBindLocation)),
    isResting = publicBool(query(_G.IsResting)) or false,
    activeWaypoint = activeWaypoint,
  }
end

local function collectCurrency()
  local copper = publicNum(query(_G.GetMoney)) or 0
  if copper < 0 then copper = 0 end
  local gold = math.floor(copper / 10000)
  local silver = math.floor((copper % 10000) / 100)
  local copperRem = math.floor(copper % 100)
  return {
    copper = math.floor(copper),
    gold = gold,
    silver = silver,
    copperRem = copperRem,
    formatted = string.format("%dg %ds %dc", gold, silver, copperRem),
  }
end

local function collectGear()
  local gear = {}
  local detailedIlvlFn = (_G.C_Item and _G.C_Item.GetDetailedItemLevelInfo) or _G.GetDetailedItemLevelInfo
  for _, entry in ipairs(EQUIP_SLOTS) do
    local slotId, slotName = entry[1], entry[2]
    local itemId = publicNum(query(_G.GetInventoryItemID, "player", slotId))
    local link = nonEmptyStr(query(_G.GetInventoryItemLink, "player", slotId))
    if itemId or link then
      local name, _, quality, ilvl, _, itemType, itemSubType = getItemInfoSafe(link or itemId)
      if not name then
        name = parseLinkName(link)
      end
      if not itemType then
        local _, instType, instSub = getItemInfoInstantSafe(link or itemId)
        itemType = nonEmptyStr(instType)
        itemSubType = nonEmptyStr(instSub)
      end
      local detailedIlvl = (link and detailedIlvlFn) and publicNum(query(detailedIlvlFn, link)) or nil
      local dur, durMax = query(_G.GetInventoryItemDurability, slotId)
      gear[#gear + 1] = {
        slotId = slotId,
        slot = slotName,
        itemId = itemId,
        name = nonEmptyStr(name),
        quality = publicNum(quality),
        itemLevel = detailedIlvl or publicNum(ilvl),
        itemType = nonEmptyStr(itemType),
        itemSubType = nonEmptyStr(itemSubType),
        enchantId = parseEnchantId(link),
        durability = publicNum(dur),
        durabilityMax = publicNum(durMax),
      }
    end
  end
  return gear
end

local function collectStats(gear)
  local powerType, powerName = query(_G.UnitPowerType, "player")
  local attributes = {}
  for _, entry in ipairs(ATTR_MAP) do
    local base, eff = query(_G.UnitStat, "player", entry[1])
    if publicNum(base) or publicNum(eff) then
      attributes[entry[2]] = {
        base = publicNum(base),
        effective = publicNum(eff),
      }
    end
  end

  local _, effArmor = query(_G.UnitArmor, "player")
  local apBase, apPos, apNeg = query(_G.UnitAttackPower, "player")
  local attackPower = publicNum(apBase) and (apBase + (publicNum(apPos) or 0) + (publicNum(apNeg) or 0)) or nil

  local rapBase, rapPos, rapNeg = query(_G.UnitRangedAttackPower, "player")
  local rangedAttackPower = publicNum(rapBase) and (rapBase + (publicNum(rapPos) or 0) + (publicNum(rapNeg) or 0)) or nil

  local spellCrit = nil
  if type(_G.GetSpellCritChance) == "function" then
    for _, entry in ipairs(SPELL_SCHOOLS) do
      local c = publicNum(query(_G.GetSpellCritChance, entry[1]))
      if c and (not spellCrit or c > spellCrit) then
        spellCrit = c
      end
    end
  end

  local spBySchool = {}
  local spMax = nil
  if type(_G.GetSpellBonusDamage) == "function" then
    for _, entry in ipairs(SPELL_SCHOOLS) do
      local bonus = publicNum(query(_G.GetSpellBonusDamage, entry[1]))
      if bonus then
        spBySchool[entry[2]] = bonus
        if not spMax or bonus > spMax then
          spMax = bonus
        end
      end
    end
  end

  local defBase, defArmor = query(_G.UnitDefense, "player")
  local defense = publicNum(defBase) and (defBase + (publicNum(defArmor) or 0)) or nil

  local hitChance = round(query(_G.GetHitModifier), 2)
  if hitChance == nil and type(_G.GetCombatRatingBonus) == "function" and _G.CR_HIT_MELEE then
    hitChance = round(query(_G.GetCombatRatingBonus, _G.CR_HIT_MELEE), 2)
  end

  local manaRegen, manaRegenCasting = query(_G.GetManaRegen)
  local mhSpeed, ohSpeed = query(_G.UnitAttackSpeed, "player")
  local mhMin, mhMax, ohMin, ohMax = query(_G.UnitDamage, "player")
  local rSpeed, rMin, rMax = query(_G.UnitRangedDamage, "player")

  local mainHandDamage = nil
  if publicNum(mhMin) and publicNum(mhMax) then
    mainHandDamage = {
      min = round(mhMin, 1),
      max = round(mhMax, 1),
      offMin = (publicNum(ohMin) and ohMin > 0) and round(ohMin, 1) or nil,
      offMax = (publicNum(ohMax) and ohMax > 0) and round(ohMax, 1) or nil,
    }
  end

  local rangedDamage = nil
  if publicNum(rMin) and publicNum(rMax) and rMax > 0 then
    rangedDamage = {
      min = round(rMin, 1),
      max = round(rMax, 1),
    }
  end

  local resistances = {}
  if type(_G.UnitResistance) == "function" then
    for _, entry in ipairs(RESISTANCE_SCHOOLS) do
      local _, totalRes = query(_G.UnitResistance, "player", entry[1])
      if publicNum(totalRes) then
        resistances[entry[2]] = totalRes
      end
    end
  end

  local avgIlvl, avgIlvlEq = query(_G.GetAverageItemLevel)
  avgIlvl = round(avgIlvl, 1)
  avgIlvlEq = round(avgIlvlEq, 1)
  if (not avgIlvlEq or avgIlvlEq <= 0) and type(gear) == "table" and #gear > 0 then
    local sum, count = 0, 0
    for _, item in ipairs(gear) do
      if item.slotId ~= 4 and item.slotId ~= 19 and item.itemLevel and item.itemLevel > 0 then
        sum = sum + item.itemLevel
        count = count + 1
      end
    end
    if count > 0 then
      avgIlvlEq = round(sum / count, 1)
      if not avgIlvl or avgIlvl <= 0 then
        avgIlvl = avgIlvlEq
      end
    end
  end

  return {
    healthMax = publicNum(query(_G.UnitHealthMax, "player")),
    powerType = publicNum(powerType),
    powerName = nonEmptyStr(powerName),
    powerMax = publicNum(query(_G.UnitPowerMax, "player", powerType)),
    attributes = attributes,
    armor = publicNum(effArmor),
    attackPower = attackPower,
    rangedAttackPower = rangedAttackPower,
    meleeCrit = round(query(_G.GetCritChance), 2),
    rangedCrit = round(query(_G.GetRangedCritChance), 2),
    spellCrit = round(spellCrit, 2),
    spellPower = {
      max = spMax,
      bySchool = spBySchool,
    },
    healingBonus = publicNum(query(_G.GetSpellBonusHealing)),
    dodge = round(query(_G.GetDodgeChance), 2),
    parry = round(query(_G.GetParryChance), 2),
    block = round(query(_G.GetBlockChance), 2),
    defense = defense,
    hitChance = hitChance,
    manaRegen = round(manaRegen, 2),
    manaRegenCasting = round(manaRegenCasting, 2),
    mainHandSpeed = round(mhSpeed, 2),
    offHandSpeed = (publicNum(ohSpeed) and ohSpeed > 0) and round(ohSpeed, 2) or nil,
    rangedSpeed = (publicNum(rSpeed) and rSpeed > 0) and round(rSpeed, 2) or nil,
    mainHandDamage = mainHandDamage,
    rangedDamage = rangedDamage,
    resistances = resistances,
    avgItemLevel = avgIlvl,
    avgItemLevelEquipped = avgIlvlEq,
  }
end

local function collectTalents()
  local unspent = publicNum(query(_G.UnitCharacterPoints, "player"))
  if unspent == nil then
    unspent = publicNum(query(_G.GetUnspentTalentPoints))
  end
  local tabs = {}

  local numTabs = publicNum(query(_G.GetNumTalentTabs)) or 0
  if numTabs > 0 and type(_G.GetTalentTabInfo) == "function" then
    for tabIdx = 1, numTabs do
      local r1, r2, r3, _, r5 = query(_G.GetTalentTabInfo, tabIdx)
      local tabName, pointsSpent = nil, 0
      if type(r1) == "string" then
        tabName = nonEmptyStr(r1)
        pointsSpent = publicNum(r3) or 0
      elseif type(r2) == "string" then
        tabName = nonEmptyStr(r2)
        pointsSpent = publicNum(r5) or publicNum(r3) or 0
      end

      local picked = {}
      local numTalents = publicNum(query(_G.GetNumTalents, tabIdx)) or 0
      if numTalents > 0 and type(_G.GetTalentInfo) == "function" then
        for tIdx = 1, numTalents do
          local tName, _, tier, column, rank, maxRank = query(_G.GetTalentInfo, tabIdx, tIdx)
          local rNum = publicNum(rank)
          if nonEmptyStr(tName) and rNum and rNum > 0 then
            picked[#picked + 1] = {
              name = tName,
              rank = rNum,
              maxRank = publicNum(maxRank),
              tier = publicNum(tier),
              column = publicNum(column),
            }
          end
        end
      end

      tabs[#tabs + 1] = {
        name = tabName or ("Tab " .. tostring(tabIdx)),
        pointsSpent = pointsSpent,
        talents = picked,
      }
    end
  else
    -- Safe fallback for Specialization-based APIs if classic talent tabs are absent.
    local getSpec = (_G.C_SpecializationInfo and _G.C_SpecializationInfo.GetSpecialization) or _G.GetSpecialization
    local getSpecInfo = (_G.C_SpecializationInfo and _G.C_SpecializationInfo.GetSpecializationInfo) or _G.GetSpecializationInfo
    if getSpec and getSpecInfo then
      local specIdx = publicNum(query(getSpec))
      if specIdx then
        local _, specName = query(getSpecInfo, specIdx)
        if nonEmptyStr(specName) then
          tabs[#tabs + 1] = {
            name = specName,
            pointsSpent = 0,
            talents = {},
          }
        end
      end
    end
  end

  return {
    unspentPoints = unspent or 0,
    tabs = tabs,
  }
end

local function classifySkillHeader(header, isAbandonable)
  local h = string.lower(header or "")
  if string.find(h, "secondary", 1, true) then
    return "secondary"
  end
  if string.find(h, "profession", 1, true) or string.find(h, "trade", 1, true) or isAbandonable == true or isAbandonable == 1 then
    return "primary"
  end
  if string.find(h, "weapon", 1, true) then
    return "weaponSkills"
  end
  return "other"
end

local function collectProfessions()
  local out = {
    primary = {},
    secondary = {},
    weaponSkills = {},
    other = {},
  }

  local numSkills = publicNum(query(_G.GetNumSkillLines))
  if numSkills and numSkills > 0 and type(_G.GetSkillLineInfo) == "function" then
    local currentHeader = ""
    for i = 1, numSkills do
      local skillName, isHeader, _, rank, _, modifier, maxRank, isAbandonable = query(_G.GetSkillLineInfo, i)
      local cleanName = nonEmptyStr(skillName)
      if cleanName then
        if isHeader == true or isHeader == 1 then
          currentHeader = cleanName
        else
          local bucket = classifySkillHeader(currentHeader, isAbandonable)
          local modNum = publicNum(modifier)
          local list = out[bucket]
          list[#list + 1] = {
            name = cleanName,
            rank = publicNum(rank),
            maxRank = publicNum(maxRank),
            modifier = (modNum and modNum ~= 0) and modNum or nil,
            category = currentHeader ~= "" and currentHeader or nil,
          }
        end
      end
    end
    return out
  end

  -- Fallback to modern GetProfessions / GetProfessionInfo when Classic skill lines are absent.
  if type(_G.GetProfessions) == "function" and type(_G.GetProfessionInfo) == "function" then
    local p1, p2, arch, fish, cook, aid = query(_G.GetProfessions)
    local function addProf(idx, bucket)
      if not publicNum(idx) then return end
      local pName, _, rank, maxRank, _, _, _, mod = query(_G.GetProfessionInfo, idx)
      if nonEmptyStr(pName) then
        local modNum = publicNum(mod)
        bucket[#bucket + 1] = {
          name = pName,
          rank = publicNum(rank),
          maxRank = publicNum(maxRank),
          modifier = (modNum and modNum ~= 0) and modNum or nil,
        }
      end
    end
    addProf(p1, out.primary)
    addProf(p2, out.primary)
    addProf(arch, out.secondary)
    addProf(fish, out.secondary)
    addProf(cook, out.secondary)
    addProf(aid, out.secondary)
  end

  return out
end

local function isValidUnitCoord(v)
  local n = publicNum(v)
  return n ~= nil and n > 0 and n <= 1
end

local function makePoi(mapId, x, y)
  local mid = publicNum(mapId)
  if not (mid and mid > 0 and isValidUnitCoord(x) and isValidUnitCoord(y)) then
    return nil
  end
  return {
    uiMapId = mid,
    x = round(x * 100, 1),
    y = round(y * 100, 1),
  }
end

-- Strictly read-only, combat-safe quest objective POI lookup (no map switching).
local function collectQuestPoi(questId, playerMapId)
  local qid = publicNum(questId)
  if not (qid and qid > 0) then
    return nil
  end

  local qLog = _G.C_QuestLog
  if qLog and type(qLog.GetNextWaypoint) == "function" then
    local mapId, x, y = query(qLog.GetNextWaypoint, qid)
    local poi = makePoi(mapId, x, y)
    if poi then return poi end
  end

  local pMap = publicNum(playerMapId)
  if pMap and pMap > 0 and qLog and type(qLog.GetNextWaypointForMap) == "function" then
    local r1, r2, r3 = query(qLog.GetNextWaypointForMap, qid, pMap)
    local poi = nil
    if r3 ~= nil then
      poi = makePoi(r1, r2, r3)
    end
    if not poi then
      poi = makePoi(pMap, r1, r2)
    end
    if poi then return poi end
  end

  if type(_G.QuestPOIGetIconInfo) == "function" then
    local _, posX, posY = query(_G.QuestPOIGetIconInfo, qid)
    if isValidUnitCoord(posX) and isValidUnitCoord(posY) then
      local taskMapId = nil
      local tq = _G.C_TaskQuest
      if tq and type(tq.GetQuestZoneID) == "function" then
        taskMapId = publicNum(query(tq.GetQuestZoneID, qid))
      end
      local mapId = (taskMapId and taskMapId > 0) and taskMapId or pMap
      local poi = makePoi(mapId, posX, posY)
      if poi then return poi end
    end
  end

  return nil
end

local function collectQuests(playerMapId)
  local quests = {}
  local qLog = _G.C_QuestLog
  if playerMapId == nil then
    local mapApi = _G.C_Map
    playerMapId = mapApi and mapApi.GetBestMapForUnit and publicNum(query(mapApi.GetBestMapForUnit, "player")) or nil
  end

  if qLog and type(qLog.GetNumQuestLogEntries) == "function" and type(qLog.GetInfo) == "function" then
    local numEntries = publicNum(query(qLog.GetNumQuestLogEntries)) or 0
    local currentHeader = nil
    for i = 1, numEntries do
      local info = query(qLog.GetInfo, i)
      if type(info) == "table" then
        if info.isHeader then
          currentHeader = nonEmptyStr(info.title)
        elseif not info.isHidden and #quests < MAX_QUESTS then
          local qid = publicNum(info.questID)
          local isComplete = nil
          if qid and type(qLog.IsComplete) == "function" then
            isComplete = publicBool(query(qLog.IsComplete, qid))
          end
          if isComplete == nil then
            isComplete = publicBool(info.isComplete) or false
          end

          local objectives = {}
          if qid and type(qLog.GetQuestObjectives) == "function" then
            local rawObjs = query(qLog.GetQuestObjectives, qid)
            if type(rawObjs) == "table" then
              for _, obj in ipairs(rawObjs) do
                if type(obj) == "table" and nonEmptyStr(obj.text) then
                  objectives[#objectives + 1] = {
                    text = nonEmptyStr(obj.text),
                    type = nonEmptyStr(obj.type),
                    finished = publicBool(obj.finished) or false,
                    numFulfilled = publicNum(obj.numFulfilled),
                    numRequired = publicNum(obj.numRequired),
                  }
                end
              end
            end
          end

          quests[#quests + 1] = {
            questId = qid,
            title = nonEmptyStr(info.title),
            level = publicNum(info.level),
            header = currentHeader,
            isComplete = isComplete,
            objectives = objectives,
            poi = collectQuestPoi(qid, playerMapId),
          }
        end
      end
    end
    return quests
  end

  -- Classic fallback.
  if type(_G.GetNumQuestLogEntries) == "function" and type(_G.GetQuestLogTitle) == "function" then
    local numEntries = publicNum(query(_G.GetNumQuestLogEntries)) or 0
    local currentHeader = nil
    for i = 1, numEntries do
      local title, level, _, isHeader, _, isComplete, _, questId = query(_G.GetQuestLogTitle, i)
      if isHeader == true or isHeader == 1 then
        currentHeader = nonEmptyStr(title)
      elseif nonEmptyStr(title) and #quests < MAX_QUESTS then
        local qid = publicNum(questId)
        local objectives = {}
        local numObj = publicNum(query(_G.GetNumQuestLeaderBoards, i)) or 0
        for j = 1, numObj do
          local desc, objType, finished = query(_G.GetQuestLogLeaderBoard, j, i)
          if nonEmptyStr(desc) then
            objectives[#objectives + 1] = {
              text = nonEmptyStr(desc),
              type = nonEmptyStr(objType),
              finished = (finished == true or finished == 1) and true or false,
            }
          end
        end
        quests[#quests + 1] = {
          questId = qid,
          title = nonEmptyStr(title),
          level = publicNum(level),
          header = currentHeader,
          isComplete = (isComplete == 1 or isComplete == true) and true or false,
          objectives = objectives,
          poi = collectQuestPoi(qid, playerMapId),
        }
      end
    end
  end

  return quests
end

local function collectPet()
  local exists = query(_G.UnitExists, "pet")
  if exists ~= true and exists ~= 1 then
    return { exists = false }
  end

  local hapCode = publicNum(query(_G.GetPetHappiness))
  local happiness = (hapCode and HAPPINESS_LABELS[hapCode]) or nil
  local loyalty = nonEmptyStr(query(_G.GetPetLoyalty))

  local foodTypes = nil
  if type(_G.GetPetFoodTypes) == "function" then
    local f1, f2, f3, f4, f5, f6 = query(_G.GetPetFoodTypes)
    local rawFoods = { f1, f2, f3, f4, f5, f6 }
    local foods = {}
    for i = 1, 6 do
      local clean = nonEmptyStr(rawFoods[i])
      if clean then foods[#foods + 1] = clean end
    end
    if #foods > 0 then foodTypes = foods end
  end

  return {
    exists = true,
    name = nonEmptyStr(query(_G.UnitName, "pet")),
    family = nonEmptyStr(query(_G.UnitCreatureFamily, "pet")),
    level = publicNum(query(_G.UnitLevel, "pet")),
    healthMax = publicNum(query(_G.UnitHealthMax, "pet")),
    happiness = happiness,
    loyalty = loyalty,
    foodTypes = foodTypes,
  }
end

local function collectBags()
  local ctn = _G.C_Container
  local getNumSlots = (ctn and ctn.GetContainerNumSlots) or _G.GetContainerNumSlots
  local getNumFree = (ctn and ctn.GetContainerNumFreeSlots) or _G.GetContainerNumFreeSlots
  local getBagName = (ctn and ctn.GetBagName) or _G.GetBagName
  local getItemInfo = (ctn and ctn.GetContainerItemInfo) or _G.GetContainerItemInfo

  local totalSlots = 0
  local freeSlots = 0
  local containers = {}
  local agg = {}

  if not getNumSlots then
    return {
      totalSlots = 0,
      freeSlots = 0,
      containers = containers,
      items = {},
    }
  end

  local maxBag = publicNum(_G.NUM_BAG_SLOTS) or 4
  for bagId = 0, maxBag do
    local slots = publicNum(query(getNumSlots, bagId)) or 0
    if slots > 0 then
      local bagFree = getNumFree and publicNum(query(getNumFree, bagId)) or nil
      local emptyCount = 0

      if getItemInfo then
        for slot = 1, slots do
          local r1, r2, _, r4, _, _, r7, _, _, r10 = query(getItemInfo, bagId, slot)
          local itemId, count, quality, itemName, link = nil, nil, nil, nil, nil
          if type(r1) == "table" then
            itemId = publicNum(r1.itemID)
            count = publicNum(r1.stackCount) or 1
            quality = publicNum(r1.quality)
            itemName = nonEmptyStr(r1.itemName)
            link = nonEmptyStr(r1.hyperlink)
          elseif r1 ~= nil then
            count = publicNum(r2) or 1
            quality = publicNum(r4)
            link = nonEmptyStr(r7)
            itemId = publicNum(r10)
          end

          if itemId or link then
            local key = itemId or link
            local entry = agg[key]
            if entry then
              entry.count = entry.count + count
              if quality and (not entry.quality or quality > entry.quality) then
                entry.quality = quality
              end
            else
              local infoName, _, infoQual, _, _, itemType = getItemInfoSafe(link or itemId)
              if not itemType then
                local _, instType = getItemInfoInstantSafe(link or itemId)
                itemType = nonEmptyStr(instType)
              end
              agg[key] = {
                itemId = itemId,
                name = nonEmptyStr(itemName) or nonEmptyStr(infoName) or parseLinkName(link),
                count = count,
                quality = quality or publicNum(infoQual),
                itemType = nonEmptyStr(itemType),
              }
            end
          else
            emptyCount = emptyCount + 1
          end
        end
      end

      if bagFree == nil then
        bagFree = emptyCount
      end
      totalSlots = totalSlots + slots
      freeSlots = freeSlots + bagFree
      containers[#containers + 1] = {
        bagId = bagId,
        name = nonEmptyStr(getBagName and query(getBagName, bagId)) or (bagId == 0 and "Backpack" or ("Bag " .. tostring(bagId))),
        slots = slots,
        free = bagFree,
      }
    end
  end

  local items = {}
  for _, entry in pairs(agg) do
    items[#items + 1] = entry
  end
  table.sort(items, function(a, b)
    local qa, qb = a.quality or -1, b.quality or -1
    if qa ~= qb then return qa > qb end
    local ca, cb = a.count or 0, b.count or 0
    if ca ~= cb then return ca > cb end
    return (a.name or "") < (b.name or "")
  end)
  if #items > MAX_BAG_ITEMS then
    local trimmed = {}
    for i = 1, MAX_BAG_ITEMS do
      trimmed[i] = items[i]
    end
    items = trimmed
  end

  return {
    totalSlots = totalSlots,
    freeSlots = freeSlots,
    containers = containers,
    items = items,
  }
end

local function collectReputations()
  local reps = {}
  local repApi = _G.C_Reputation

  if repApi and type(repApi.GetNumFactions) == "function" and type(repApi.GetFactionDataByIndex) == "function" then
    local num = publicNum(query(repApi.GetNumFactions)) or 0
    for i = 1, num do
      if #reps >= MAX_REPUTATIONS then break end
      local data = query(repApi.GetFactionDataByIndex, i)
      if type(data) == "table" then
        local skip = data.isHeader and not data.isHeaderWithRep
        local name = nonEmptyStr(data.name)
        if not skip and name then
          local standingId = publicNum(data.reaction)
          reps[#reps + 1] = {
            name = name,
            standingId = standingId,
            standing = standingId and STANDING_LABELS[standingId] or nil,
            value = publicNum(data.currentStanding),
            min = publicNum(data.currentReactionThreshold),
            max = publicNum(data.nextReactionThreshold),
          }
        end
      end
    end
    return reps
  end

  if type(_G.GetNumFactions) == "function" and type(_G.GetFactionInfo) == "function" then
    local num = publicNum(query(_G.GetNumFactions)) or 0
    for i = 1, num do
      if #reps >= MAX_REPUTATIONS then break end
      local name, _, standingId, barMin, barMax, barValue, _, _, isHeader, _, hasRep = query(_G.GetFactionInfo, i)
      local skip = (isHeader == true or isHeader == 1) and not (hasRep == true or hasRep == 1)
      if not skip and nonEmptyStr(name) then
        local sid = publicNum(standingId)
        reps[#reps + 1] = {
          name = nonEmptyStr(name),
          standingId = sid,
          standing = sid and STANDING_LABELS[sid] or nil,
          value = publicNum(barValue),
          min = publicNum(barMin),
          max = publicNum(barMax),
        }
      end
    end
  end

  return reps
end

local function parseRankNumber(rankStr)
  local s = nonEmptyStr(rankStr)
  if not s then return 0 end
  local n = string.match(s, "(%d+)")
  return n and tonumber(n) or 0
end

local function isSpellPassiveSafe(spellId, subName, explicitPassive, slot, bookType)
  if explicitPassive == true then return true end
  if subName and string.lower(subName) == "passive" then return true end
  if spellId and _G.C_Spell and type(_G.C_Spell.IsSpellPassive) == "function" then
    if query(_G.C_Spell.IsSpellPassive, spellId) == true then return true end
  end
  if type(_G.IsPassiveSpell) == "function" then
    if slot and bookType and query(_G.IsPassiveSpell, slot, bookType) == true then return true end
    if spellId and query(_G.IsPassiveSpell, spellId) == true then return true end
  end
  return false
end

local function collectSpells()
  local byName = {}

  local function recordSpell(name, rank, spellId, tabName)
    if not name then return end
    local rankNum = parseRankNumber(rank)
    local prev = byName[name]
    if not prev
      or rankNum > prev._rankNum
      or (rankNum == prev._rankNum and (spellId or 0) > (prev.spellId or 0))
    then
      byName[name] = {
        name = name,
        rank = nonEmptyStr(rank),
        spellId = spellId,
        tab = tabName,
        _rankNum = rankNum,
      }
    end
  end

  local sb = _G.C_SpellBook
  if sb and type(sb.GetNumSpellBookSkillLines) == "function" and type(sb.GetSpellBookSkillLineInfo) == "function" and type(sb.GetSpellBookItemInfo) == "function" then
    local bank = (_G.Enum and _G.Enum.SpellBookSpellBank and _G.Enum.SpellBookSpellBank.Player) or 0
    local spellTypeEnum = (_G.Enum and _G.Enum.SpellBookItemType and _G.Enum.SpellBookItemType.Spell) or 1
    local numLines = publicNum(query(sb.GetNumSpellBookSkillLines)) or 0
    for lineIdx = 1, numLines do
      local line = query(sb.GetSpellBookSkillLineInfo, lineIdx)
      if type(line) == "table" and not line.shouldHide and not (publicNum(line.offSpecID) and line.offSpecID > 0) then
        local tabName = nonEmptyStr(line.name)
        local offset = publicNum(line.itemIndexOffset) or 0
        local count = publicNum(line.numSpellBookItems) or 0
        for slot = offset + 1, offset + count do
          local item = query(sb.GetSpellBookItemInfo, slot, bank)
          if type(item) == "table" and not item.isOffSpec then
            local iType = public(item.itemType)
            if iType == spellTypeEnum or iType == "SPELL" then
              local sName, sSub = nil, nil
              if type(sb.GetSpellBookItemName) == "function" then
                sName, sSub = query(sb.GetSpellBookItemName, slot, bank)
              end
              sName = nonEmptyStr(sName) or nonEmptyStr(item.name)
              sSub = nonEmptyStr(sSub) or nonEmptyStr(item.subName)
              local spellId = publicNum(item.spellID) or publicNum(item.actionID)
              if sName and not isSpellPassiveSafe(spellId, sSub, publicBool(item.isPassive), nil, nil) then
                recordSpell(sName, sSub, spellId, tabName)
              end
            end
          end
        end
      end
    end
  elseif type(_G.GetNumSpellTabs) == "function" and type(_G.GetSpellTabInfo) == "function" then
    local bookType = _G.BOOKTYPE_SPELL or "spell"
    local numTabs = publicNum(query(_G.GetNumSpellTabs)) or 0
    for tabIdx = 1, numTabs do
      local tabName, _, offset, numSlots = query(_G.GetSpellTabInfo, tabIdx)
      local cleanTab = nonEmptyStr(tabName)
      local offNum = publicNum(offset) or 0
      local cntNum = publicNum(numSlots) or 0
      for slot = offNum + 1, offNum + cntNum do
        local itemType, spellId = query(_G.GetSpellBookItemInfo, slot, bookType)
        if itemType == "SPELL" then
          local sName, sSub = query(_G.GetSpellBookItemName, slot, bookType)
          local cleanName = nonEmptyStr(sName)
          local cleanSub = nonEmptyStr(sSub)
          local sid = publicNum(spellId)
          if cleanName and not isSpellPassiveSafe(sid, cleanSub, nil, slot, bookType) then
            recordSpell(cleanName, cleanSub, sid, cleanTab)
          end
        end
      end
    end
  end

  local spells = {}
  for _, entry in pairs(byName) do
    entry._rankNum = nil
    spells[#spells + 1] = entry
  end
  table.sort(spells, function(a, b)
    local ta, tb = a.tab or "", b.tab or ""
    if ta ~= tb then return ta < tb end
    return (a.name or "") < (b.name or "")
  end)
  if #spells > MAX_SPELLS then
    local trimmed = {}
    for i = 1, MAX_SPELLS do
      trimmed[i] = spells[i]
    end
    spells = trimmed
  end

  return spells
end

local function collectRoleplaySettings()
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
    guildNote = publicStr(raw.guildNote) or "",
    trackPeople = raw.trackPeople ~= false,
    readerChatButton = raw.readerChatButton ~= false,
  }
  if publicBool(raw.roleplayActive) ~= nil then
    out.roleplayActive = raw.roleplayActive == true
  end
  return out
end

local function collectCompanionPeople()
  local sq = _G.SquanchOn
  if not (type(sq) == "table" and type(sq.GetCompanionPeople) == "function") then
    return nil
  end
  local ok, raw = pcall(sq.GetCompanionPeople, sq, 60)
  if not ok or type(raw) ~= "table" then
    return nil
  end
  local out = {}
  local maxN = math.min(#raw, 60)
  for i = 1, maxN do
    local p = raw[i]
    if type(p) == "table" then
      local name = nonEmptyStr(p.name)
      if name then
        local recentLines = nil
        if type(p.recentLines) == "table" and #p.recentLines > 0 then
          recentLines = {}
          local maxL = math.min(#p.recentLines, 5)
          for j = 1, maxL do
            local line = nonEmptyStr(p.recentLines[j])
            if line then
              recentLines[#recentLines + 1] = string.sub(line, 1, 180)
            end
          end
          if #recentLines == 0 then recentLines = nil end
        end
        out[#out + 1] = {
          name = name,
          realm = nonEmptyStr(p.realm),
          classFile = nonEmptyStr(p.classFile),
          className = nonEmptyStr(p.className),
          race = nonEmptyStr(p.race),
          level = publicNum(p.level),
          guild = nonEmptyStr(p.guild),
          faction = nonEmptyStr(p.faction),
          zone = nonEmptyStr(p.zone),
          firstSeen = publicNum(p.firstSeen),
          lastSeen = publicNum(p.lastSeen),
          interactions = publicNum(p.interactions),
          stance = nonEmptyStr(p.stance),
          summary = nonEmptyStr(p.summary),
          note = nonEmptyStr(p.note),
          source = nonEmptyStr(p.source),
          recentLines = recentLines,
        }
      end
    end
  end
  return out
end

local lastExportMono = 0
local timerPending = false
local pendingReason = nil
local pendingAfterCombat = false
local fallbackDueAt = nil

function addon:ExportSnapshot(reason)
  local now = publicNum(query(_G.time)) or 0
  local iso = nonEmptyStr(query(_G.date, "!%Y-%m-%dT%H:%M:%SZ", now))
    or nonEmptyStr(query(_G.date, "!%Y-%m-%dT%H:%M:%SZ"))
    or tostring(now)

  local charKey, identity = collectIdentity(now, iso, reason)
  if not charKey or not identity then
    return nil
  end

  local db = self:EnsureDB()
  local existing = db.characters[charKey]
  local inCombat = _G.InCombatLockdown and _G.InCombatLockdown() or false
  local isExplicit = (reason == "reload" or reason == "logout" or reason == "command" or reason == "slash")

  -- During PLAYER_LOGOUT teardown, WoW unit/inventory/quest APIs may already
  -- return zeroes or empty tables; never clobber an existing valid character
  -- snapshot (or create a torn-down zeroed entry) in SavedVariables.
  if reason == "logout" then
    local hpMax = publicNum(query(_G.UnitHealthMax, "player")) or 0
    local level = publicNum(identity.level) or 0
    if hpMax <= 0 or level <= 0 then
      local prevHpMax = type(existing) == "table" and type(existing.stats) == "table"
        and (publicNum(existing.stats.healthMax) or 0) or 0
      local prevLevel = type(existing) == "table" and type(existing.identity) == "table"
        and (publicNum(existing.identity.level) or 0) or 0
      if prevHpMax > 0 or prevLevel > 0 then
        db.schemaVersion = SCHEMA_VERSION
        db.lastCharacter = charKey
        if not publicNum(db.lastExportedAt) or db.lastExportedAt <= 0 then
          db.lastExportedAt = (type(existing.identity) == "table" and publicNum(existing.identity.exportedAt)) or now
        end
        lastExportMono = publicNum(query(_G.GetTime)) or lastExportMono
        return {
          charKey = charKey,
          exportedAt = (type(existing.identity) == "table" and publicNum(existing.identity.exportedAt)) or db.lastExportedAt or now,
          exportedIso = (type(existing.identity) == "table" and nonEmptyStr(existing.identity.exportedIso)) or iso,
          gearCount = type(existing.gear) == "table" and #existing.gear or 0,
          questCount = type(existing.quests) == "table" and #existing.quests or 0,
          bagItems = (type(existing.bags) == "table" and type(existing.bags.items) == "table") and #existing.bags.items or 0,
          spellCount = type(existing.spells) == "table" and #existing.spells or 0,
        }
      end
      return nil
    end
  end

  -- During combat, never run heavy scans for background events; keep light
  -- identity/location fresh and defer full scan until PLAYER_REGEN_ENABLED.
  if inCombat and not isExplicit and type(existing) == "table" then
    existing.identity = identity
    existing.location = collectLocation()
    local rp = collectRoleplaySettings()
    if rp ~= nil then existing.roleplay = rp end
    db.schemaVersion = SCHEMA_VERSION
    db.lastCharacter = charKey
    db.lastExportedAt = now
    lastExportMono = publicNum(query(_G.GetTime)) or lastExportMono
    pendingAfterCombat = true
    pendingReason = reason or "combat_deferred"
    return {
      charKey = charKey,
      exportedAt = now,
      exportedIso = iso,
      gearCount = type(existing.gear) == "table" and #existing.gear or 0,
      questCount = type(existing.quests) == "table" and #existing.quests or 0,
      bagItems = (type(existing.bags) == "table" and type(existing.bags.items) == "table") and #existing.bags.items or 0,
      spellCount = type(existing.spells) == "table" and #existing.spells or 0,
    }
  end

  local location = collectLocation()
  local currency = collectCurrency()
  local gear = collectGear()
  local stats = collectStats(gear)
  local talents = collectTalents()
  local professions = collectProfessions()
  local quests = collectQuests(location and location.uiMapId or nil)
  local pet = collectPet()
  local bags = collectBags()
  local reputations = collectReputations()
  local spells = collectSpells()
  local roleplay = collectRoleplaySettings()
  local people = collectCompanionPeople()

  db.schemaVersion = SCHEMA_VERSION
  db.lastCharacter = charKey
  db.lastExportedAt = now
  db.characters[charKey] = {
    identity = identity,
    location = location,
    stats = stats,
    currency = currency,
    gear = gear,
    talents = talents,
    professions = professions,
    quests = quests,
    pet = pet,
    bags = bags,
    reputations = reputations,
    spells = spells,
    roleplay = roleplay,
    people = people,
  }

  lastExportMono = publicNum(query(_G.GetTime)) or lastExportMono
  return {
    charKey = charKey,
    exportedAt = now,
    exportedIso = iso,
    gearCount = #gear,
    questCount = #quests,
    bagItems = #bags.items,
    spellCount = #spells,
  }
end

local exportFrame = CreateFrame("Frame", "ObsidienceExportEventFrame")

local function runScheduledExport()
  timerPending = false
  fallbackDueAt = nil
  local reason = pendingReason or "event"
  pendingReason = nil
  if _G.InCombatLockdown and _G.InCombatLockdown() then
    pendingAfterCombat = true
    pendingReason = reason
    return
  end
  pcall(addon.ExportSnapshot, addon, reason)
end

function addon:ScheduleExport(reason, delayOverride)
  if _G.InCombatLockdown and _G.InCombatLockdown() then
    pendingAfterCombat = true
    pendingReason = reason or pendingReason or "combat_end"
    return
  end
  pendingReason = reason or pendingReason or "event"
  if timerPending then return end

  local now = publicNum(query(_G.GetTime)) or 0
  local elapsed = now - lastExportMono
  local delay = delayOverride or MIN_EXPORT_INTERVAL
  if lastExportMono > 0 and elapsed < MIN_EXPORT_INTERVAL then
    delay = math.max(delay, MIN_EXPORT_INTERVAL - elapsed)
  end
  if delay < MIN_EXPORT_INTERVAL and not delayOverride then
    delay = MIN_EXPORT_INTERVAL
  end

  timerPending = true
  if _G.C_Timer and type(_G.C_Timer.After) == "function" then
    _G.C_Timer.After(delay, runScheduledExport)
  else
    fallbackDueAt = now + delay
    exportFrame:SetScript("OnUpdate", function(self)
      if not fallbackDueAt then
        self:SetScript("OnUpdate", nil)
        return
      end
      local t = publicNum(query(_G.GetTime)) or 0
      if t >= fallbackDueAt then
        self:SetScript("OnUpdate", nil)
        runScheduledExport()
      end
    end)
  end
end

local IMMEDIATE_EVENTS = {
  "PLAYER_ENTERING_WORLD",
  "PLAYER_LOGOUT",
  "PLAYER_REGEN_ENABLED",
}

local THROTTLED_EVENTS = {
  "ZONE_CHANGED_NEW_AREA",
  "ZONE_CHANGED",
  "ZONE_CHANGED_INDOORS",
  "PLAYER_LEVEL_UP",
  "PLAYER_XP_UPDATE",
  "PLAYER_MONEY",
  "PLAYER_EQUIPMENT_CHANGED",
  "BAG_UPDATE_DELAYED",
  "QUEST_LOG_UPDATE",
  "CHARACTER_POINTS_CHANGED",
  "PLAYER_TALENT_UPDATE",
  "LEARNED_SPELL_IN_TAB",
  "SPELLS_CHANGED",
  "SKILL_LINES_CHANGED",
  "UPDATE_FACTION",
  "UNIT_PET",
  "PET_UI_UPDATE",
  "USER_WAYPOINT_UPDATED",
}

for _, evt in ipairs(IMMEDIATE_EVENTS) do
  pcall(exportFrame.RegisterEvent, exportFrame, evt)
end
for _, evt in ipairs(THROTTLED_EVENTS) do
  pcall(exportFrame.RegisterEvent, exportFrame, evt)
end

exportFrame:SetScript("OnEvent", function(_, event, arg1)
  if event == "PLAYER_ENTERING_WORLD" then
    pcall(addon.ExportSnapshot, addon, "entering_world")
    -- Follow-up refresh once item/quest/bag caches finish populating after zoning.
    addon:ScheduleExport("post_entering_world", 3.0)
  elseif event == "PLAYER_LOGOUT" then
    pcall(addon.ExportSnapshot, addon, "logout")
  elseif event == "PLAYER_REGEN_ENABLED" then
    if pendingAfterCombat then
      local r = pendingReason or "combat_end"
      pendingAfterCombat = false
      pendingReason = nil
      addon:ScheduleExport(r, MIN_EXPORT_INTERVAL)
    end
  elseif event == "UNIT_PET" then
    if arg1 == "player" then
      addon:ScheduleExport("unit_pet")
    end
  else
    addon:ScheduleExport(string.lower(event))
  end
end)
