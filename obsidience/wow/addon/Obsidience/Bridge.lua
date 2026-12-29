-- Obsidience WoW Companion: Executive-to-WoW input bridge and command receiver.
-- Owns the hidden paste receiver (F12), live RP context copy binding (ALT-F12),
-- dev reload hotkey (CTRL-SHIFT-F12), /obsbridge slash command, and
-- OBSWAY/OBSCMD (plus legacy SQWAY/SQCMD) dispatch.

local addonName, addon = ...
addon = addon or {}
_G.ObsidienceBridge = addon

BINDING_HEADER_OBSIDIENCE = "Obsidience"
BINDING_NAME_OBSIDIENCE_BRIDGE_PASTE = "Obsidience Bridge Paste"
BINDING_NAME_OBSIDIENCE_BRIDGE_COPY = "Obsidience Bridge Copy Context"

local PASTE_DEBOUNCE_SECONDS = 0.25
local PASTE_AUTOCLOSE_SECONDS = 0.50
local PASTE_MAX_LETTERS = 8192

local ALLOWED_DISPLAY_CVARS = {
  HDROutput = true,
  HDRBrightness = true,
  useHDRBrightness = true,
  HDRPeakBrightness = true,
  useHDRPeakBrightness = true,
  HDRFactor = true,
  Gamma = true,
  Contrast = true,
  Brightness = true,
  RenderScale = true,
  ResampleQuality = true,
  ResampleSharpness = true,
  ResampleAlwaysSharpen = true,
  maxFPS = true,
  useMaxFPS = true,
  graphicsQuality = true,
  graphicsShadowQuality = true,
  shadowMode = true,
  shadowSoft = true,
  shadowNumCascades = true,
  shadowTextureSize = true,
  giQuality = true,
  graphicsComputeEffects = true,
  volumeFogLevel = true,
  graphicsSSAO = true,
  SSAO = true,
  graphicsLiquidDetail = true,
  waterDetail = true,
  graphicsPBRLiquidDetail = true,
  pbrLiquidDetail = true,
  graphicsDepthEffects = true,
  graphicsParticleDensity = true,
  graphicsViewDistance = true,
  graphicsEnvironmentDetail = true,
  graphicsGroundClutter = true,
  groundEffectDensity = true,
  groundEffectDist = true,
  terrainLodDist = true,
  farclip = true,
  horizonClip = true,
  horizonStart = true,
  ffxAntiAliasingMode = true,
  textureFilteringMode = true,
  Sound_OutputSampleRate = true,
  Sound_NumChannels = true,
  Sound_MaxCacheSizeInBytes = true,
  Sound_MaxCacheableSizeInBytes = true,
  Sound_DSPBufferSize = true,
  Sound_EnableDSPEffects = true,
  Sound_EnableReverb = true,
  Sound_EnablePositionalLowPassFilter = true,
  Sound_EnableArmorFoleySoundForSelf = true,
  Sound_EnableArmorFoleySoundForOthers = true,
  Sound_EnableAmbience = true,
  Sound_EnablePetSounds = true,
  Sound_EnableEmoteSounds = true,
  Sound_EnableSoundWhenGameIsInBG = true,
  Sound_ListenerAtCharacter = true,
  Sound_AmbienceHighpassDSPCutoff = true,
  Sound_NPCHighpassDSPCutoff = true,
  Sound_AllyPlayerHighpassDSPCutoff = true,
  Sound_EnemyPlayerHighpassDSPCutoff = true,
}

local KITHARA_AUDIO_PROFILE_VERSION = "kithara_48k_v1"
local KITHARA_AUDIO_CVARS = {
  Sound_OutputSampleRate = "48000",
  Sound_NumChannels = "128",
  Sound_MaxCacheSizeInBytes = "268435456",
  Sound_MaxCacheableSizeInBytes = "10485760",
  Sound_DSPBufferSize = "0",
  Sound_EnableDSPEffects = "1",
  Sound_EnableReverb = "1",
  Sound_EnablePositionalLowPassFilter = "1",
  Sound_EnableArmorFoleySoundForSelf = "1",
  Sound_EnableArmorFoleySoundForOthers = "1",
  Sound_EnableAmbience = "1",
  Sound_EnablePetSounds = "1",
  Sound_EnableEmoteSounds = "1",
  Sound_EnableSoundWhenGameIsInBG = "1",
  Sound_AmbienceHighpassDSPCutoff = "25",
  Sound_NPCHighpassDSPCutoff = "25",
  Sound_AllyPlayerHighpassDSPCutoff = "25",
  Sound_EnemyPlayerHighpassDSPCutoff = "25",
}

local function applyKitharaAudioProfileOnce()
  local db = addon:EnsureDB()
  if type(db) ~= "table" or db.appliedAudioProfile == KITHARA_AUDIO_PROFILE_VERSION then
    return false
  end
  local setter = (_G.C_CVar and _G.C_CVar.SetCVar) or _G.SetCVar
  if type(setter) ~= "function" then
    return false
  end
  for k, v in pairs(KITHARA_AUDIO_CVARS) do
    pcall(setter, k, v)
  end
  db.appliedAudioProfile = KITHARA_AUDIO_PROFILE_VERSION
  if type(_G.Sound_GameSystem_RestartSoundSystem) == "function" then
    pcall(_G.Sound_GameSystem_RestartSoundSystem)
  end
  return true
end

local ALLOWED_SLASH_HANDLERS = {
  ["/obsbridge"] = "OBSIDIENCEBRIDGE",
  ["/sqms"] = "SQMS",
  ["/squanchon"] = "SQUANCHER",
  ["/squancher"] = "SQUANCHER",
  ["/sqway"] = "SQUANCHONWAYPOINT",
  ["/way"] = "SQUANCHONWAYPOINT",
  ["/sqedit"] = "SQUANCHEREDIT",
  ["/sqplates"] = "SQUANCHONPLATES",
  ["/sqauras"] = "SQUANCHONAURAS",
  ["/sqnameplates"] = "SQUANCHERNAMEPLATES",
  ["/tni"] = "SQUANCHERNAMEPLATES",
  ["/sqcrosshairs"] = "SQMSTARGETCROSSHAIRS",
  ["/sqreader"] = "SQUANCHONREADER",
  ["/sqknowledge"] = "SQUANCHONREADER",
  ["/sqpeople"] = "SQUANCHONPEOPLE",
}

local bindingOwner = nil
local pasteTriggerBtn = nil
local devReloadBtn = nil
local pasteBox = nil
local pasteOpenedAt = nil
local pendingHardware = nil
local lastTriggerOpenAt = nil
local lastReloadExportAt = nil
local pendingBindings = false
local zoneCache = nil
local dbLoaded = false
local squanchOnRegistered = false

local diag = {
  clicks = 0,
  opens = 0,
  pastes = 0,
  lastOpenAt = 0,
  lastPayloadAt = 0,
  lastText = "",
  lastResult = "idle",
  bindingApplied = false,
  copyBindingApplied = false,
  reloadBindingApplied = false,
  updatedAt = 0,
}
addon.diag = diag

local function safeCall(fn, ...)
  if type(fn) ~= "function" then return nil end
  local ok, a, b, c = pcall(fn, ...)
  if ok then return a, b, c end
  return nil
end

local function trim(text)
  if type(text) ~= "string" then return "" end
  return (text:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function nowEpoch()
  return safeCall(_G.time) or 0
end

local function nowMono()
  return safeCall(_G.GetTime) or 0
end

function addon:ChatNotice(msg)
  if _G.DEFAULT_CHAT_FRAME and _G.DEFAULT_CHAT_FRAME.AddMessage then
    _G.DEFAULT_CHAT_FRAME:AddMessage("|cff66ccffObsidience:|r " .. tostring(msg))
  end
end

function addon:EnsureDB()
  if type(_G.ObsidienceDB) ~= "table" then
    _G.ObsidienceDB = {}
  end
  local db = _G.ObsidienceDB
  if type(db.characters) ~= "table" then
    db.characters = {}
  end
  if type(db.bridgeDiag) ~= "table" then
    db.bridgeDiag = {}
  end
  if type(db.chatLog) ~= "table" then
    db.chatLog = {}
  end
  if type(db.chatSeq) ~= "number" then
    db.chatSeq = 0
  end
  return db
end

local function persistDiag()
  diag.updatedAt = nowEpoch()
  if not dbLoaded then return end
  local db = addon:EnsureDB()
  local dst = db.bridgeDiag
  dst.clicks = diag.clicks
  dst.opens = diag.opens
  dst.pastes = diag.pastes
  dst.lastOpenAt = diag.lastOpenAt
  dst.lastPayloadAt = diag.lastPayloadAt
  dst.lastText = diag.lastText
  dst.lastResult = diag.lastResult
  dst.bindingApplied = diag.bindingApplied
  dst.copyBindingApplied = diag.copyBindingApplied
  dst.reloadBindingApplied = diag.reloadBindingApplied
  dst.updatedAt = diag.updatedAt
end

function addon:PersistDiag()
  persistDiag()
end

local function buildZoneCache()
  if zoneCache then return zoneCache end
  zoneCache = {}
  local mapApi = _G.C_Map
  if not (mapApi and mapApi.GetMapChildrenInfo) then return zoneCache end
  local ok, children = pcall(mapApi.GetMapChildrenInfo, 947, nil, true)
  if ok and type(children) == "table" then
    for _, info in ipairs(children) do
      if info and info.mapID and info.name and info.name ~= "" then
        local key = string.lower(info.name)
        local existing = zoneCache[key]
        if not existing or (info.mapType == 3 and existing.mapType ~= 3) then
          zoneCache[key] = { mapID = info.mapID, name = info.name, mapType = info.mapType }
        end
      end
    end
  end
  return zoneCache
end

local function resolveMap(zoneOrId)
  local mapApi = _G.C_Map
  if not zoneOrId or zoneOrId == "" then
    local current = mapApi and mapApi.GetBestMapForUnit and safeCall(mapApi.GetBestMapForUnit, "player")
    if current then
      local info = mapApi.GetMapInfo and safeCall(mapApi.GetMapInfo, current)
      return current, (info and info.name) or ("Map " .. tostring(current))
    end
    return nil, nil
  end
  local num = tonumber(zoneOrId)
  if num and num > 0 then
    local info = mapApi and mapApi.GetMapInfo and safeCall(mapApi.GetMapInfo, num)
    return num, (info and info.name) or ("Map " .. tostring(num))
  end
  local needle = string.lower(trim(tostring(zoneOrId)))
  local cache = buildZoneCache()
  local exact = cache[needle]
  if exact then return exact.mapID, exact.name end
  for key, entry in pairs(cache) do
    if string.find(key, needle, 1, true) then
      return entry.mapID, entry.name
    end
  end
  return nil, nil
end

function addon:ClearWaypoint(silent)
  local sq = _G.SquanchOn
  if sq and type(sq.ClearWaypoint) == "function" then
    local ok, res = pcall(sq.ClearWaypoint, sq, silent and true or false)
    if ok then
      if self.ScheduleExport then self:ScheduleExport("waypoint_clear") end
      return res ~= false
    end
  end
  if _G.C_SuperTrack and _G.C_SuperTrack.SetSuperTrackedUserWaypoint then
    pcall(_G.C_SuperTrack.SetSuperTrackedUserWaypoint, false)
  end
  if _G.C_Map and _G.C_Map.ClearUserWaypoint then
    pcall(_G.C_Map.ClearUserWaypoint)
  end
  if sq and type(sq.NotifyUserWaypointChanged) == "function" then
    pcall(sq.NotifyUserWaypointChanged, sq, nil, false)
  end
  if not silent then
    self:ChatNotice("Waypoint cleared.")
  end
  if self.ScheduleExport then self:ScheduleExport("waypoint_clear") end
  return true
end

function addon:SetWaypoint(mapOrZone, x, y, label)
  local sq = _G.SquanchOn
  if sq and type(sq.SetWaypoint) == "function" then
    local ok, res = pcall(sq.SetWaypoint, sq, mapOrZone, x, y, label)
    if ok then
      if self.ScheduleExport then self:ScheduleExport("waypoint_set") end
      return res ~= false
    end
  end

  local mapApi = _G.C_Map
  local pointApi = _G.UiMapPoint
  if not (mapApi and pointApi and mapApi.SetUserWaypoint and pointApi.CreateFromCoordinates) then
    self:ChatNotice("Native user waypoint API unavailable.")
    return false
  end

  local mapID, mapName = resolveMap(mapOrZone)
  if not mapID then
    self:ChatNotice("Unknown zone/map: " .. tostring(mapOrZone))
    return false
  end

  if mapApi.CanSetUserWaypointOnMap then
    local canSet = safeCall(mapApi.CanSetUserWaypointOnMap, mapID)
    if canSet == false then
      self:ChatNotice("Cannot place a user waypoint on " .. tostring(mapName) .. " (map " .. tostring(mapID) .. ").")
      return false
    end
  end

  local nx, ny = tonumber(x), tonumber(y)
  if not (nx and ny) then
    self:ChatNotice("Invalid waypoint coordinates.")
    return false
  end
  if nx > 1.0 or ny > 1.0 then
    nx, ny = nx / 100.0, ny / 100.0
  end
  nx = math.max(0.001, math.min(0.999, nx))
  ny = math.max(0.001, math.min(0.999, ny))

  local point = pointApi.CreateFromCoordinates(mapID, nx, ny)
  local ok, err = pcall(function()
    if _G.C_SuperTrack then
      if type(_G.C_SuperTrack.ClearAllSuperTracked) == "function" then
        pcall(_G.C_SuperTrack.ClearAllSuperTracked)
      end
      if type(_G.C_SuperTrack.SetSuperTrackedQuestID) == "function" then
        pcall(_G.C_SuperTrack.SetSuperTrackedQuestID, 0)
      end
    end
    mapApi.SetUserWaypoint(point)
    if _G.C_SuperTrack and _G.C_SuperTrack.SetSuperTrackedUserWaypoint then
      _G.C_SuperTrack.SetSuperTrackedUserWaypoint(true)
    end
  end)
  if not ok then
    self:ChatNotice("Failed to set waypoint: " .. tostring(err))
    return false
  end

  if _G.C_Timer and type(_G.C_Timer.After) == "function"
      and _G.C_SuperTrack and type(_G.C_SuperTrack.SetSuperTrackedUserWaypoint) == "function" then
    _G.C_Timer.After(0, function()
      if _G.C_Map and type(_G.C_Map.HasUserWaypoint) == "function" then
        local hasOk, hasWp = pcall(_G.C_Map.HasUserWaypoint)
        if hasOk and hasWp == false then
          return
        end
      end
      pcall(_G.C_SuperTrack.SetSuperTrackedUserWaypoint, true)
    end)
  end

  if sq and type(sq.NotifyUserWaypointChanged) == "function" then
    pcall(sq.NotifyUserWaypointChanged, sq, point, true)
  end

  local cleanLabel = trim(label and tostring(label) or "")
  local coordStr = string.format("%s (%.1f, %.1f)", mapName or ("Map " .. tostring(mapID)), nx * 100, ny * 100)
  if cleanLabel ~= "" then
    self:ChatNotice(string.format("Waypoint set: %s — %s", cleanLabel, coordStr))
  else
    self:ChatNotice("Waypoint set: " .. coordStr)
  end
  if self.ScheduleExport then self:ScheduleExport("waypoint_set") end
  return true
end

local function closePasteBox()
  pasteOpenedAt = nil
  pendingHardware = nil
  if pasteBox then
    pasteBox:SetText("")
    pasteBox:ClearFocus()
    pasteBox:Hide()
  end
end

local function triggerReload(reason)
  if addon.ExportSnapshot then
    pcall(addon.ExportSnapshot, addon, reason or "reload")
  end
  persistDiag()
  if _G.C_UI and _G.C_UI.Reload then
    _G.C_UI.Reload()
  elseif _G.ReloadUI then
    _G.ReloadUI()
  end
end

local function formatExportSummary(summary)
  if type(summary) ~= "table" then
    return "Snapshot exported."
  end
  return string.format(
    "Exported %s (gear=%d quests=%d bags=%d spells=%d at %s).",
    tostring(summary.charKey or "?"),
    tonumber(summary.gearCount) or 0,
    tonumber(summary.questCount) or 0,
    tonumber(summary.bagItems) or 0,
    tonumber(summary.spellCount) or 0,
    tostring(summary.exportedIso or summary.exportedAt or "?")
  )
end

function addon:PrintStatus()
  local bindAct = (_G.GetBindingAction and safeCall(_G.GetBindingAction, "F12", true)) or "none"
  local copyAct = (_G.GetBindingAction and safeCall(_G.GetBindingAction, "ALT-F12", true)) or "none"
  local reloadAct = (_G.GetBindingAction and safeCall(_G.GetBindingAction, "CTRL-SHIFT-F12", true)) or "none"
  local kd = (_G.GetCVar and safeCall(_G.GetCVar, "ActionButtonUseKeyDown")) or "?"
  local db = dbLoaded and _G.ObsidienceDB or nil
  local lastChar = (db and db.lastCharacter) or "none"
  local lastExp = (db and db.lastExportedAt) or 0
  local chatCount = (db and type(db.chatLog) == "table") and #db.chatLog or 0
  self:ChatNotice(string.format(
    "Status: F12->%s | Copy->%s | Reload->%s | KeyDown=%s | clicks=%d opens=%d pastes=%d | chat=%d | last=%s | text=%q | export=%s@%s",
    tostring(bindAct),
    tostring(copyAct),
    tostring(reloadAct),
    tostring(kd),
    diag.clicks,
    diag.opens,
    diag.pastes,
    chatCount,
    tostring(diag.lastResult),
    string.sub(tostring(diag.lastText or ""), 1, 60),
    tostring(lastChar),
    tostring(lastExp)
  ))
end

local function registerWithSquanchOn()
  local sq = _G.SquanchOn
  if not (sq and type(sq.RegisterCompanionBridge) == "function") then
    return false
  end
  local ok = pcall(sq.RegisterCompanionBridge, sq, {
    voiceActive = true,
    onSelect = function(evt)
      if type(evt) ~= "table" then return end
      if evt.action == "chat" and evt.chat ~= nil and type(addon.SendRPChat) == "function" then
        if type(evt.chat) == "table" then
          local ch = evt.chat.channel or "SAY"
          local tgt = evt.chat.target or "-"
          local msg = evt.chat.message or evt.chat.text
          if type(msg) == "string" and msg ~= "" then
            pcall(addon.SendRPChat, addon, ch, tgt, msg)
          end
        elseif type(evt.chat) == "string" and evt.chat ~= "" then
          pcall(addon.SendRPChat, addon, "SAY", "-", evt.chat)
        end
      elseif evt.action == "waypoint" and type(addon.ScheduleExport) == "function" then
        pcall(addon.ScheduleExport, addon, "waypoint_set")
      end
      if type(addon.PushTelemetryEvent) == "function" then
        pcall(addon.PushTelemetryEvent, addon, "panel_select", evt)
      end
    end,
    onVoiceControl = function(evt)
      if type(evt) ~= "table" then return end
      if type(addon.PushTelemetryEvent) == "function" then
        pcall(addon.PushTelemetryEvent, addon, "voice_control", evt)
      end
    end,
    onVoiceFinished = function(evt)
      if type(addon.PushTelemetryEvent) == "function" then
        pcall(addon.PushTelemetryEvent, addon, "tts_finished", type(evt) == "table" and evt or {})
      end
    end,
    isSilentVoiceId = function(voiceId)
      if type(addon.IsTelemetryVoiceId) == "function" then
        local ok, silent = pcall(addon.IsTelemetryVoiceId, addon, voiceId)
        return ok and silent == true
      end
      return false
    end,
    onSpatialSpeak = function(evt)
      if type(evt) == "table" and type(addon.SendSpatialPacket) == "function" then
        pcall(addon.SendSpatialPacket, addon, evt)
      end
    end,
    onSpatialPose = function(evt)
      if type(evt) == "table" and type(addon.SendSpatialPacket) == "function" then
        pcall(addon.SendSpatialPacket, addon, evt)
      end
    end,
    onSpatialControl = function(evt)
      if type(evt) == "table" and type(addon.SendSpatialPacket) == "function" then
        pcall(addon.SendSpatialPacket, addon, evt)
      end
    end,
    onRoleplayChanged = function()
      if type(addon.ScheduleTelemetryState) == "function" then
        pcall(addon.ScheduleTelemetryState, addon, 0.05)
      end
      if type(addon.ScheduleExport) == "function" then
        pcall(addon.ScheduleExport, addon, "roleplay_changed")
      end
    end,
    onReaderToggle = function()
      if type(addon.ScheduleTelemetryState) == "function" then
        pcall(addon.ScheduleTelemetryState, addon, 0.05)
      end
    end,
    onFriendAdded = function(evt)
      if type(evt) == "table" and type(addon.PushTelemetryEvent) == "function" then
        pcall(addon.PushTelemetryEvent, addon, "friend_added", evt)
      end
      if type(addon.ScheduleTelemetryState) == "function" then
        pcall(addon.ScheduleTelemetryState, addon, 0.05)
      end
      if type(addon.ScheduleExport) == "function" then
        pcall(addon.ScheduleExport, addon, "friend_added")
      end
    end,
  })
  if ok then
    squanchOnRegistered = true
    if type(addon.PushKnowledgeFeed) == "function" then
      pcall(addon.PushKnowledgeFeed)
    end
  end
  return ok
end

local function hasPrefixed(text, suffix)
  return string.find(text, "OBS" .. suffix, 1, true) ~= nil
    or string.find(text, "SQ" .. suffix, 1, true) ~= nil
end

local function matchPrefixed(text, suffixPattern)
  local a, b, c, d = string.match(text, "OBS" .. suffixPattern)
  if a ~= nil then return a, b, c, d end
  return string.match(text, "SQ" .. suffixPattern)
end

function addon:ConsumePayload(raw, isHardwareEvent)
  if type(raw) ~= "string" or raw == "" then return false end
  -- WoW EditBoxes automatically escape pasted '|' into '||' (anti-link-injection).
  -- Normalize '||' -> '|' and accept either '~' or '|' as field delimiters.
  local unescaped = raw:gsub("||", "|")
  local norm = unescaped:gsub("~", "|")
  local body = norm:gsub("|END%s*$", "")
  diag.lastText = string.sub(norm, 1, 160)
  diag.lastPayloadAt = nowEpoch()

  -- Protected chat/emote commands require a real WoW hardware event
  -- (OnEnterPressed after Ctrl+V, or /obsbridge slash execution).
  local chatChan, chatTarget, chatMsg = matchPrefixed(body, "CMD|CHAT|([^|\r\n]+)|([^|\r\n]*)|([^\r\n]+)")
  if chatChan and chatMsg then
    if not isHardwareEvent then
      pendingHardware = norm
      pasteOpenedAt = nowMono()
      diag.lastResult = "pending_hardware:chat:" .. string.upper(chatChan)
      return false
    end
    pendingHardware = nil
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if type(self.SendRPChat) == "function" then
      self:SendRPChat(chatChan, chatTarget, chatMsg)
    else
      diag.lastResult = "chat_module_missing"
      persistDiag()
    end
    return true
  end

  local emoteToken, emoteTarget = matchPrefixed(body, "CMD|EMOTE|([^|\r\n]+)|([^|\r\n]*)")
  if not emoteToken then
    emoteToken = matchPrefixed(body, "CMD|EMOTE|([^|\r\n]+)")
    emoteTarget = ""
  end
  if emoteToken then
    if not isHardwareEvent then
      pendingHardware = norm
      pasteOpenedAt = nowMono()
      diag.lastResult = "pending_hardware:emote:" .. string.upper(emoteToken)
      return false
    end
    pendingHardware = nil
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if type(self.DoRPEmote) == "function" then
      self:DoRPEmote(emoteToken, emoteTarget)
    else
      diag.lastResult = "chat_module_missing"
      persistDiag()
    end
    return true
  end

  local panelJson = matchPrefixed(unescaped, "CMD[|~]PANEL[|~]SHOW[|~](.+)")
  if panelJson then
    panelJson = trim(panelJson:gsub("[|~]END%s*$", ""))
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.ShowCompanionPanel) == "function" then
      local ok, shown = pcall(sq.ShowCompanionPanel, sq, panelJson)
      if not ok then
        diag.lastResult = "cmd:panel:err:" .. string.sub(tostring(shown), 1, 80)
        addon:ChatNotice("Companion panel error: " .. tostring(shown))
      else
        diag.lastResult = (shown ~= false) and "cmd:panel:show" or "cmd:panel:show_failed"
      end
    else
      diag.lastResult = "squanchon_panel_unavailable"
    end
    persistDiag()
    return true
  end

  if hasPrefixed(body, "CMD|PANEL|CLOSE") then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local sq = _G.SquanchOn
    if sq and type(sq.CloseCompanionPanel) == "function" then
      pcall(sq.CloseCompanionPanel, sq)
      diag.lastResult = "cmd:panel:close"
    else
      diag.lastResult = "squanchon_panel_unavailable"
    end
    persistDiag()
    return true
  end

  local activityJson = matchPrefixed(unescaped, "CMD[|~]ACTIVITY[|~](.+)")
  if activityJson then
    activityJson = trim(activityJson:gsub("[|~]END%s*$", ""))
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.SetCompanionActivity) == "function" then
      local ok, res = pcall(sq.SetCompanionActivity, sq, activityJson)
      if not ok then
        diag.lastResult = "cmd:activity:err:" .. string.sub(tostring(res), 1, 80)
      else
        diag.lastResult = (res ~= false) and "cmd:activity:ok" or "cmd:activity:failed"
      end
    else
      diag.lastResult = "squanchon_activity_unavailable"
    end
    persistDiag()
    return true
  end

  local personJson = matchPrefixed(unescaped, "CMD[|~]PERSON[|~](.+)")
  if personJson then
    personJson = trim(personJson:gsub("[|~]END%s*$", ""))
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.UpsertCompanionPerson) == "function" then
      local ok, res = pcall(sq.UpsertCompanionPerson, sq, personJson)
      if not ok then
        diag.lastResult = "cmd:person:err:" .. string.sub(tostring(res), 1, 80)
      else
        diag.lastResult = (res ~= false) and "cmd:person:ok" or "cmd:person:failed"
      end
    else
      diag.lastResult = "squanchon_person_unavailable"
    end
    persistDiag()
    return true
  end

  local rpActive = matchPrefixed(body, "CMD|ROLEPLAY|ACTIVE|([01])")
  if rpActive ~= nil then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.SetRoleplaySetting) == "function" then
      local ok, res = pcall(sq.SetRoleplaySetting, sq, "roleplayActive", rpActive == "1", true)
      if not ok then
        diag.lastResult = "cmd:roleplay:err:" .. string.sub(tostring(res), 1, 80)
      else
        diag.lastResult = "cmd:roleplay:active:" .. rpActive
      end
    else
      diag.lastResult = "squanchon_roleplay_unavailable"
    end
    persistDiag()
    return true
  end

  local rpCu = matchPrefixed(unescaped, "CMD[|~]RP[|~]CU[|~](.*)")
  if rpCu ~= nil then
    local cuText = trim(rpCu:gsub("[|~]END%s*$", ""))
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.SetRoleplayCurrently) == "function" then
      local ok, res = pcall(sq.SetRoleplayCurrently, sq, cuText)
      if not ok then
        diag.lastResult = "cmd:rp:cu:err:" .. string.sub(tostring(res), 1, 80)
      else
        diag.lastResult = "cmd:rp:cu:ok"
      end
    elseif type(_G.msp) == "table" and type(_G.msp.my) == "table" then
      _G.msp.my.CU = cuText
      if type(_G.msp.Update) == "function" then
        pcall(_G.msp.Update, _G.msp)
      end
      diag.lastResult = "cmd:rp:cu:msp"
    else
      diag.lastResult = "rp_cu_unavailable"
    end
    if type(self.ScheduleTelemetryState) == "function" then
      pcall(self.ScheduleTelemetryState, self, 0.1)
    end
    persistDiag()
    return true
  end

  local rpStatus = matchPrefixed(unescaped, "CMD[|~]RP[|~]STATUS[|~]([A-Za-z]+)")
  if rpStatus ~= nil then
    local st = string.lower(trim(rpStatus))
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.SetRoleplayStatus) == "function" then
      local ok, res = pcall(sq.SetRoleplayStatus, sq, st)
      if not ok then
        diag.lastResult = "cmd:rp:status:err:" .. string.sub(tostring(res), 1, 80)
      else
        diag.lastResult = "cmd:rp:status:" .. tostring(res or st)
      end
    elseif type(_G.msp) == "table" and type(_G.msp.my) == "table" then
      local fcMap = { ooc = "1", ic = "2", lfc = "3", storyteller = "4", st = "4" }
      _G.msp.my.FC = fcMap[st] or "2"
      if type(_G.msp.Update) == "function" then
        pcall(_G.msp.Update, _G.msp)
      end
      diag.lastResult = "cmd:rp:status:msp:" .. st
    else
      diag.lastResult = "rp_status_unavailable"
    end
    if type(self.ScheduleTelemetryState) == "function" then
      pcall(self.ScheduleTelemetryState, self, 0.1)
    end
    persistDiag()
    return true
  end

  if hasPrefixed(body, "CMD|READER|TOGGLE") then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.ToggleCompanionReader) == "function" then
      pcall(sq.ToggleCompanionReader, sq)
      diag.lastResult = "cmd:reader:toggle"
    else
      diag.lastResult = "squanchon_reader_unavailable"
    end
    persistDiag()
    return true
  end

  if hasPrefixed(body, "CMD|READER|CLOSE") then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local sq = _G.SquanchOn
    if sq and type(sq.CloseCompanionReader) == "function" then
      pcall(sq.CloseCompanionReader, sq)
      diag.lastResult = "cmd:reader:close"
    else
      diag.lastResult = "squanchon_reader_unavailable"
    end
    persistDiag()
    return true
  end

  local readerTab = matchPrefixed(body, "CMD|READER|SHOW|([^|\r\n]*)")
  if readerTab ~= nil or hasPrefixed(body, "CMD|READER|SHOW") then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.OpenCompanionReader) == "function" then
      local tab = trim(readerTab or "")
      if tab ~= "" then
        pcall(sq.OpenCompanionReader, sq, tab)
      else
        pcall(sq.OpenCompanionReader, sq)
      end
      diag.lastResult = (tab ~= "") and ("cmd:reader:show:" .. tab) or "cmd:reader:show"
    else
      diag.lastResult = "squanchon_reader_unavailable"
    end
    persistDiag()
    return true
  end

  if hasPrefixed(body, "CMD|RELOAD") then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "cmd:reload"
    closePasteBox()
    triggerReload("reload")
    return true
  end

  if hasPrefixed(body, "CMD|EXPORT") or hasPrefixed(body, "CMD|SNAPSHOT") then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "cmd:export"
    closePasteBox()
    local summary = nil
    if self.ExportSnapshot then
      local ok, res = pcall(self.ExportSnapshot, self, "command")
      if ok then summary = res end
    end
    persistDiag()
    self:ChatNotice(formatExportSummary(summary))
    return true
  end

  local reticleMode = matchPrefixed(body, "CMD|RETICLE|([^|\r\n]*)")
  if reticleMode ~= nil then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "cmd:reticle:" .. reticleMode
    closePasteBox()
    persistDiag()
    local sq = _G.SquanchOn
    if sq and sq.HordeReticle and type(sq.HordeReticle.Test) == "function" then
      pcall(sq.HordeReticle.Test, sq.HordeReticle, reticleMode)
    end
    return true
  end

  local voiceState = matchPrefixed(body, "CMD|VOICE|([^|\r\n]*)")
  if voiceState ~= nil then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "cmd:voice:" .. voiceState
    closePasteBox()
    persistDiag()
    local sq = _G.SquanchOn
    if sq and type(sq.SetCompanionVoiceState) == "function" then
      pcall(sq.SetCompanionVoiceState, sq, voiceState)
    elseif sq and sq.HordeReticle and type(sq.HordeReticle.SetVoiceState) == "function" then
      pcall(sq.HordeReticle.SetVoiceState, sq.HordeReticle, voiceState)
    end
    return true
  end

  if hasPrefixed(body, "CMD|STATUS") then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "cmd:status"
    closePasteBox()
    persistDiag()
    self:PrintStatus()
    return true
  end

  if hasPrefixed(body, "CMD|SOUNDRESTART") then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local ok = type(_G.Sound_GameSystem_RestartSoundSystem) == "function"
      and pcall(_G.Sound_GameSystem_RestartSoundSystem)
    diag.lastResult = ok and "cmd:soundrestart:ok" or "cmd:soundrestart:unavailable"
    persistDiag()
    return true
  end

  local cvarName, cvarVal = matchPrefixed(body, "CMD|CVAR|([%w_]+)|([^|\r\n]+)")
  if cvarName and cvarVal ~= nil then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    if ALLOWED_DISPLAY_CVARS[cvarName] then
      local setter = (_G.C_CVar and _G.C_CVar.SetCVar) or _G.SetCVar
      local ok = type(setter) == "function" and pcall(setter, cvarName, cvarVal)
      diag.lastResult = ok and ("cmd:cvar:" .. cvarName .. "=" .. cvarVal) or ("cmd:cvar_failed:" .. cvarName)
      persistDiag()
      if ok then
        self:ChatNotice("Set " .. cvarName .. " = " .. cvarVal)
      end
    else
      diag.lastResult = "cmd:cvar_denied:" .. cvarName
      persistDiag()
    end
    return true
  end

  local slashCmd, slashArgs = matchPrefixed(body, "CMD|SLASH|(/[^|\r\n]+)|([^|\r\n]*)")
  if not slashCmd then
    slashCmd = matchPrefixed(body, "CMD|SLASH|(/[^|\r\n]+)")
    slashArgs = ""
  end
  if slashCmd then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local key = ALLOWED_SLASH_HANDLERS[string.lower(slashCmd)]
    local fn = key and _G.SlashCmdList and _G.SlashCmdList[key]
    if type(fn) == "function" then
      diag.lastResult = "cmd:slash:" .. slashCmd
      persistDiag()
      pcall(fn, slashArgs or "")
    else
      diag.lastResult = "cmd:slash_unknown:" .. slashCmd
      persistDiag()
    end
    return true
  end

  if hasPrefixed(body, "WAY|CLEAR") then
    diag.pastes = diag.pastes + 1
    diag.lastResult = "clear"
    closePasteBox()
    self:ClearWaypoint(false)
    persistDiag()
    return true
  end

  local mapStr, xStr, yStr, label = matchPrefixed(body, "WAY|(%d+)|([%d%.]+)|([%d%.]+)|([^|\r\n]*)")
  if not mapStr then
    mapStr, xStr, yStr = matchPrefixed(body, "WAY|(%d+)|([%d%.]+)|([%d%.]+)")
    label = ""
  end
  if mapStr and xStr and yStr then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local ok = self:SetWaypoint(tonumber(mapStr), tonumber(xStr), tonumber(yStr), label)
    diag.lastResult = ok and ("ok:" .. mapStr .. ":" .. xStr .. "," .. yStr) or ("set_failed:" .. mapStr)
    persistDiag()
    return true
  end

  local zoneName, zx, zy, zlabel = matchPrefixed(body, "WAY|ZONE|([^|\r\n]+)|([%d%.]+)|([%d%.]+)|([^|\r\n]*)")
  if not zoneName then
    zoneName, zx, zy = matchPrefixed(body, "WAY|ZONE|([^|\r\n]+)|([%d%.]+)|([%d%.]+)")
    zlabel = ""
  end
  if zoneName and zx and zy then
    diag.pastes = diag.pastes + 1
    closePasteBox()
    local ok = self:SetWaypoint(zoneName, tonumber(zx), tonumber(zy), zlabel)
    diag.lastResult = ok and ("ok:" .. zoneName .. ":" .. zx .. "," .. zy) or ("set_failed:" .. zoneName)
    persistDiag()
    return true
  end

  return false
end

function addon:EnsurePasteTriggerButton()
  if pasteTriggerBtn then return pasteTriggerBtn end
  local btn = CreateFrame("Button", "ObsidienceBridgePasteTrigger", UIParent)
  btn:SetSize(1, 1)
  btn:SetPoint("TOP", UIParent, "TOP", 0, -40)
  btn:EnableMouse(false)
  -- Critical when ActionButtonUseKeyDown=1 (default on WoW Forever): register
  -- both down and up, and debounce the matching key-up edge so F12 opens once
  -- on key-down without clearing/re-focusing while Ctrl+V arrives.
  btn:RegisterForClicks("AnyDown", "AnyUp")
  btn:SetScript("OnClick", function()
    diag.clicks = diag.clicks + 1
    local t = nowMono()
    if lastTriggerOpenAt and (t - lastTriggerOpenAt) < PASTE_DEBOUNCE_SECONDS then
      return
    end
    lastTriggerOpenAt = t
    addon:OpenPaste()
  end)
  pasteTriggerBtn = btn
  return btn
end

function addon:EnsureDevReloadButton()
  if devReloadBtn then return devReloadBtn end
  local btn = CreateFrame("Button", "ObsidienceDevReloadButton", UIParent, "SecureActionButtonTemplate")
  btn:SetSize(1, 1)
  btn:SetPoint("TOP", UIParent, "TOP", 0, -40)
  btn:EnableMouse(false)
  btn:RegisterForClicks("AnyDown", "AnyUp")
  btn:SetAttribute("type", "macro")
  btn:SetAttribute("macrotext", "/reload")
  btn:SetScript("PreClick", function()
    local t = nowMono()
    if lastReloadExportAt and (t - lastReloadExportAt) < 0.5 then
      return
    end
    lastReloadExportAt = t
    if addon.ExportSnapshot then
      pcall(addon.ExportSnapshot, addon, "reload")
    end
    persistDiag()
  end)
  devReloadBtn = btn
  return btn
end

local VOICE_STATE_KEYBINDS = {
  { key = "CTRL-SHIFT-F7",  state = "answered",  ttl = 1.5 },
  { key = "CTRL-SHIFT-F8",  state = "listening", ttl = 20.0 },
  { key = "CTRL-SHIFT-F9",  state = "thinking",  ttl = 24.0 },
  { key = "CTRL-SHIFT-F10", state = "speaking",  ttl = 30.0 },
  { key = "CTRL-SHIFT-F11", state = "idle",      ttl = 0 },
}

local voiceStateButtons = {}

function addon:ApplyVoiceStateBindings(ownerFrame)
  if not ownerFrame or type(_G.SetOverrideBindingClick) ~= "function" then return end
  for _, spec in ipairs(VOICE_STATE_KEYBINDS) do
    local btnName = "ObsidienceVoiceStateBtn_" .. spec.state
    local btn = voiceStateButtons[spec.state] or _G[btnName]
    if not btn then
      btn = CreateFrame("Button", btnName, UIParent)
      btn:SetSize(1, 1)
      btn:SetPoint("TOP", UIParent, "TOP", 0, -40)
      btn:EnableMouse(false)
      btn:RegisterForClicks("AnyDown", "AnyUp")
      local lastAt = 0
      btn:SetScript("OnClick", function()
        local t = nowMono()
        if (t - lastAt) < 0.08 then return end
        lastAt = t
        local sq = _G.SquanchOn
        if sq and type(sq.SetCompanionVoiceState) == "function" then
          pcall(sq.SetCompanionVoiceState, sq, spec.state, spec.ttl)
        elseif sq and sq.HordeReticle and type(sq.HordeReticle.SetVoiceState) == "function" then
          pcall(sq.HordeReticle.SetVoiceState, sq.HordeReticle, spec.state, spec.ttl)
        end
      end)
      voiceStateButtons[spec.state] = btn
    end
    safeCall(_G.SetOverrideBindingClick, ownerFrame, true, spec.key, btnName, "LeftButton")
  end
end

function addon:ApplyBindings()
  if _G.InCombatLockdown and _G.InCombatLockdown() then
    pendingBindings = true
    return
  end
  pendingBindings = false

  if not bindingOwner then
    bindingOwner = CreateFrame("Frame", "ObsidienceBridgeBindingOwner", UIParent)
  end
  if _G.ClearOverrideBindings then
    safeCall(_G.ClearOverrideBindings, bindingOwner)
  end

  self:EnsurePasteTriggerButton()
  if type(self.EnsureCopyTriggerButton) == "function" then
    self:EnsureCopyTriggerButton()
  end
  self:EnsureDevReloadButton()

  diag.reloadBindingApplied = false
  if _G.SetOverrideBindingClick then
    safeCall(_G.SetOverrideBindingClick, bindingOwner, true, "CTRL-SHIFT-F12", "ObsidienceDevReloadButton", "LeftButton")
    diag.reloadBindingApplied = true
  end

  diag.bindingApplied = false
  if not (_G.GetBindingKey and safeCall(_G.GetBindingKey, "OBSIDIENCE_BRIDGE_PASTE")) then
    if _G.SetOverrideBindingClick then
      safeCall(_G.SetOverrideBindingClick, bindingOwner, true, "F12", "ObsidienceBridgePasteTrigger", "LeftButton")
      diag.bindingApplied = true
    elseif _G.SetOverrideBinding then
      safeCall(_G.SetOverrideBinding, bindingOwner, true, "F12", "OBSIDIENCE_BRIDGE_PASTE")
      diag.bindingApplied = true
    end
  end

  diag.copyBindingApplied = false
  if not (_G.GetBindingKey and safeCall(_G.GetBindingKey, "OBSIDIENCE_BRIDGE_COPY")) then
    if _G.SetOverrideBindingClick then
      safeCall(_G.SetOverrideBindingClick, bindingOwner, true, "ALT-F12", "ObsidienceBridgeCopyTrigger", "LeftButton")
      diag.copyBindingApplied = true
    elseif _G.SetOverrideBinding then
      safeCall(_G.SetOverrideBinding, bindingOwner, true, "ALT-F12", "OBSIDIENCE_BRIDGE_COPY")
      diag.copyBindingApplied = true
    end
  end
  if type(self.ApplyReflexEmoteBindings) == "function" then
    self:ApplyReflexEmoteBindings(bindingOwner)
  end
  if type(self.ApplyVoiceStateBindings) == "function" then
    self:ApplyVoiceStateBindings(bindingOwner)
  end
  persistDiag()
end

local function ensurePasteBox()
  if pasteBox then return pasteBox end
  local box = CreateFrame("EditBox", "ObsidienceBridgePasteBox", UIParent)
  box:SetSize(240, 20)
  box:SetPoint("TOP", UIParent, "TOP", 0, -40)
  box:SetFrameStrata("DIALOG")
  box:SetFontObject("ChatFontNormal")
  box:SetAutoFocus(false)
  box:SetMultiLine(false)
  box:SetMaxLetters(PASTE_MAX_LETTERS)
  box:SetAlpha(0.01)
  box:EnableMouse(false)
  box:EnableKeyboard(true)

  box:SetScript("OnTextChanged", function(self)
    local text = self:GetText()
    if text and text ~= "" then
      addon:ConsumePayload(text, false)
    end
  end)
  box:SetScript("OnEscapePressed", closePasteBox)
  box:SetScript("OnEnterPressed", function(self)
    local text = self:GetText()
    if (not text or text == "") and pendingHardware then
      text = pendingHardware
    end
    addon:ConsumePayload(text, true)
    closePasteBox()
  end)
  box:SetScript("OnEditFocusLost", function()
    if pasteOpenedAt then
      closePasteBox()
    end
  end)
  box:SetScript("OnUpdate", function()
    if not pasteOpenedAt then return end
    if (nowMono() - pasteOpenedAt) >= PASTE_AUTOCLOSE_SECONDS then
      closePasteBox()
    end
  end)
  box:Hide()
  pasteBox = box
  return box
end

function addon:OpenPaste()
  local box = ensurePasteBox()
  pendingHardware = nil
  pasteOpenedAt = nowMono()
  diag.opens = diag.opens + 1
  diag.lastOpenAt = pasteOpenedAt
  persistDiag()
  box:SetText("")
  box:Show()
  box:SetFocus()
end

local function handleSlash(raw)
  local msg = trim(raw or "")
  local lower = string.lower(msg)
  if msg == "" or lower == "help" then
    addon:ChatNotice("Usage: /obsbridge status | tel | export | reload | copy | panel | chat <chan> <msg> | <OBSWAY/OBSCMD payload>")
    return
  end
  if lower == "status" then
    addon:PrintStatus()
    return
  end
  if lower == "tel" or lower == "telemetry" then
    if type(addon.GetTelemetryStatus) == "function" and type(addon.PushTelemetryState) == "function" then
      local pushed = addon:PushTelemetryState()
      local st = addon:GetTelemetryStatus()
      addon:ChatNotice(string.format(
        "SAPI telemetry: voiceId=%s pushed=%s sent=%d queued=%d",
        tostring(st.voiceId or "none"),
        tostring(pushed),
        tonumber(st.sent) or 0,
        tonumber(st.queued) or 0
      ))
    else
      addon:ChatNotice("Chat telemetry module not loaded.")
    end
    return
  end
  if lower == "copy" then
    if type(addon.OpenCopy) == "function" then
      addon:OpenCopy()
    else
      addon:ChatNotice("Chat module not loaded.")
    end
    return
  end
  if lower == "panel" then
    if not squanchOnRegistered then registerWithSquanchOn() end
    local sq = _G.SquanchOn
    if sq and type(sq.ToggleCompanionPanel) == "function" then
      pcall(sq.ToggleCompanionPanel, sq)
    else
      diag.lastResult = "squanchon_panel_unavailable"
      persistDiag()
      addon:ChatNotice("SquanchOn companion panel unavailable.")
    end
    return
  end
  if lower == "panel close" then
    local sq = _G.SquanchOn
    if sq and type(sq.CloseCompanionPanel) == "function" then
      pcall(sq.CloseCompanionPanel, sq)
    else
      diag.lastResult = "squanchon_panel_unavailable"
      persistDiag()
      addon:ChatNotice("SquanchOn companion panel unavailable.")
    end
    return
  end
  local chatRest = string.match(msg, "^[Cc][Hh][Aa][Tt]%s+(.+)$")
  if chatRest then
    if type(addon.SendRPChat) ~= "function" then
      addon:ChatNotice("Chat module not loaded.")
      return
    end
    local chan, body = string.match(chatRest, "^(%S+)%s+(.+)$")
    if not chan or not body then
      addon:ChatNotice("Usage: /obsbridge chat <say|yell|emote|party|raid|guild> <msg> OR /obsbridge chat <whisper|channel> <target> <msg>")
      return
    end
    local ok, reason
    local upperChan = string.upper(chan)
    if upperChan == "WHISPER" or upperChan == "CHANNEL" then
      local target, tMsg = string.match(body, "^(%S+)%s+(.+)$")
      if not target or not tMsg then
        addon:ChatNotice("Usage: /obsbridge chat " .. string.lower(chan) .. " <target> <msg>")
        return
      end
      ok, reason = addon:SendRPChat(upperChan, target, tMsg)
    else
      ok, reason = addon:SendRPChat(chan, "-", body)
    end
    if not ok then
      addon:ChatNotice("Chat failed: " .. tostring(reason))
    end
    return
  end
  if lower == "export" or lower == "snapshot" then
    local summary = nil
    if addon.ExportSnapshot then
      local ok, res = pcall(addon.ExportSnapshot, addon, "slash")
      if ok then summary = res end
    end
    persistDiag()
    addon:ChatNotice(formatExportSummary(summary))
    return
  end
  if lower == "reload" then
    triggerReload("reload")
    return
  end
  if addon:ConsumePayload(msg, true) then
    return
  end
  addon:ChatNotice("Unrecognized bridge command or payload: " .. msg)
end

SLASH_OBSIDIENCEBRIDGE1 = "/obsbridge"
SlashCmdList["OBSIDIENCEBRIDGE"] = handleSlash

local hookedChatSanitizers = {}
local sanitizingChatBoxes = {}
local chatActivateHooked = false

local PROTOCOL_PREFIXES = {
  "OBSCMD~", "OBSCMD|", "OBSWAY~", "OBSWAY|",
  "SQCMD~",  "SQCMD|",  "SQWAY~",  "SQWAY|",
}

local function stripProtocolPayloads(rawText)
  if type(rawText) ~= "string" or rawText == "" then return nil end
  if _G.issecretvalue and _G.issecretvalue(rawText) then return nil end
  local norm = rawText:gsub("||", "|")
  local changed = false
  for _ = 1, 4 do
    local earliestStart = nil
    for _, pfx in ipairs(PROTOCOL_PREFIXES) do
      local s = string.find(norm, pfx, 1, true)
      if s and (not earliestStart or s < earliestStart) then
        earliestStart = s
      end
    end
    if not earliestStart then
      break
    end
    changed = true
    local prefix = string.sub(norm, 1, earliestStart - 1)
    local rest = string.sub(norm, earliestStart)
    local _, endStop = string.find(rest, "[|~]END")
    local suffix = endStop and string.sub(rest, endStop + 1) or ""
    norm = prefix .. suffix
  end
  if not changed then
    return nil
  end
  return (norm:gsub("|", "||"))
end

local function isBridgeBox(editBox)
  if not editBox then return true end
  if editBox == pasteBox or editBox == _G.ObsidienceBridgePasteBox or editBox == _G.ObsidienceBridgeCopyBox then
    return true
  end
  if type(editBox.GetName) == "function" then
    local ok, name = pcall(editBox.GetName, editBox)
    if ok and (name == "ObsidienceBridgePasteBox" or name == "ObsidienceBridgeCopyBox") then
      return true
    end
  end
  return false
end

local function hookOneChatEditBoxSanitizer(editBox)
  if type(editBox) ~= "table" or hookedChatSanitizers[editBox] or isBridgeBox(editBox) then
    return
  end
  if type(editBox.HookScript) ~= "function" then
    return
  end
  local ok = pcall(editBox.HookScript, editBox, "OnTextChanged", function(self)
    if sanitizingChatBoxes[self] then return end
    local okText, text = pcall(self.GetText, self)
    if not okText or type(text) ~= "string" or text == "" then return end
    local cleaned = stripProtocolPayloads(text)
    if cleaned ~= nil and cleaned ~= text then
      sanitizingChatBoxes[self] = true
      pcall(self.SetText, self, cleaned)
      sanitizingChatBoxes[self] = nil
      diag.lastResult = "chat_editbox_sanitized"
    end
  end)
  if ok then
    hookedChatSanitizers[editBox] = true
  end
end

local function hookChatEditBoxes()
  for i = 1, 10 do
    hookOneChatEditBoxSanitizer(_G["ChatFrame" .. i .. "EditBox"])
  end
  local defFrame = _G.DEFAULT_CHAT_FRAME
  if type(defFrame) == "table" and defFrame.editBox then
    hookOneChatEditBoxSanitizer(defFrame.editBox)
  end
  if not chatActivateHooked and type(_G.hooksecurefunc) == "function" and type(_G.ChatEdit_ActivateChat) == "function" then
    local ok = pcall(_G.hooksecurefunc, "ChatEdit_ActivateChat", function(editBox)
      hookOneChatEditBoxSanitizer(editBox)
    end)
    if ok then
      chatActivateHooked = true
    end
  end
end

local eventFrame = CreateFrame("Frame", "ObsidienceBridgeEventFrame")
eventFrame:RegisterEvent("ADDON_LOADED")
eventFrame:RegisterEvent("PLAYER_LOGIN")
eventFrame:RegisterEvent("PLAYER_ENTERING_WORLD")
eventFrame:RegisterEvent("PLAYER_REGEN_ENABLED")
eventFrame:SetScript("OnEvent", function(_, event, arg1)
  if event == "ADDON_LOADED" then
    if arg1 == addonName then
      dbLoaded = true
      addon:EnsureDB()
      persistDiag()
    end
  elseif event == "PLAYER_LOGIN" or event == "PLAYER_ENTERING_WORLD" then
    addon:ApplyBindings()
    hookChatEditBoxes()
    pcall(applyKitharaAudioProfileOnce)
    if event == "PLAYER_LOGIN" or not squanchOnRegistered then
      registerWithSquanchOn()
    end
  elseif event == "PLAYER_REGEN_ENABLED" then
    if pendingBindings then
      addon:ApplyBindings()
    end
  end
end)
