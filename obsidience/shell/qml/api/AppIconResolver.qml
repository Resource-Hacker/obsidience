pragma Singleton
pragma ComponentBehavior: Bound

import QtQml
import Quickshell
import Quickshell.Io

// Resolves application desktop icons reliably across the Obsidience bar,
// Start panel (ApplicationLauncher), and Applications pane.
//
// Primary resolution uses Quickshell.iconPath(name, true) against the active
// Qt icon theme (Papirus-Dark -> hicolor). If Qt's startup icon-theme cache
// misses a newly installed icon (e.g. a package or Steam game installed after
// Quickshell started) or a pixmap-only icon, a bounded one-shot disk lookup
// resolves the real file:// path once and caches it for the session.
Singleton {
    id: root

    property int cacheRevision: 0
    property var _diskCache: ({})
    property var _queue: []
    property string _activeLookup: ""

    readonly property string _diskLookupScript: [
        "import os, sys",
        "name = sys.argv[1].strip()",
        "if not name or '/' in name or name.startswith('.'): sys.exit(0)",
        "targets = {name, name.lower()}",
        "exts = ('.svg', '.png', '.xpm', '.ico')",
        "theme_roots = [",
        "    os.path.expanduser('~/.local/share/icons/hicolor'),",
        "    os.path.expanduser('~/.local/share/icons'),",
        "    '/usr/share/icons/Papirus-Dark',",
        "    '/usr/share/icons/Papirus',",
        "    '/usr/share/icons/hicolor',",
        "    '/usr/share/icons/Adwaita',",
        "    '/usr/share/icons/AdwaitaLegacy',",
        "]",
        "size_pref = ('scalable', '64x64', '48x48', '128x128', '32x32', '256x256', '24x24', '22x22', '512x512', '16x16')",
        "best = None",
        "best_rank = (999, 999, 999)",
        "for t_idx, base_dir in enumerate(theme_roots):",
        "    if not os.path.isdir(base_dir): continue",
        "    for dp, _, files in os.walk(base_dir, followlinks=True):",
        "        for fn in files:",
        "            stem, ext = os.path.splitext(fn)",
        "            if ext.lower() not in exts: continue",
        "            if stem not in targets and stem.lower() not in targets: continue",
        "            rel = os.path.relpath(dp, base_dir)",
        "            s_rank = 50",
        "            for i, tok in enumerate(size_pref):",
        "                if tok in rel: s_rank = i; break",
        "            e_rank = exts.index(ext.lower())",
        "            rank = (0 if stem == name else 1, s_rank, t_idx * 4 + e_rank)",
        "            if rank < best_rank:",
        "                best_rank = rank",
        "                best = os.path.join(dp, fn)",
        "if not best and os.path.isdir('/usr/share/pixmaps'):",
        "    for fn in os.listdir('/usr/share/pixmaps'):",
        "        stem, ext = os.path.splitext(fn)",
        "        if ext.lower() in exts and (stem in targets or stem.lower() in targets):",
        "            best = os.path.join('/usr/share/pixmaps', fn)",
        "            break",
        "if best: print('file://' + best)"
    ].join("\n")

    function _cleanName(value) {
        return String(value || "").trim()
    }

    function _uniqueList(values) {
        const out = []
        for (let i = 0; i < values.length; i += 1) {
            const v = _cleanName(values[i])
            if (v !== "" && out.indexOf(v) < 0) {
                out.push(v)
            }
        }
        return out
    }

    function _lookupDesktopEntry(appId) {
        const raw = _cleanName(appId)
        if (!raw) {
            return null
        }
        const heuristic = DesktopEntries.heuristicLookup(raw)
        if (heuristic) {
            return heuristic
        }
        const lower = raw.toLowerCase()
        const strippedExe = lower.endsWith(".exe") ? lower.slice(0, -4) : lower
        const entries = DesktopEntries.applications.values || []
        for (let i = 0; i < entries.length; i += 1) {
            const entry = entries[i]
            if (!entry) {
                continue
            }
            const wm = _cleanName(entry.startupClass).toLowerCase()
            const id = _cleanName(entry.id).toLowerCase().replace(/\.desktop$/, "")
            const name = _cleanName(entry.name).toLowerCase()
            if ((wm && (wm === lower || wm === strippedExe))
                    || (id && (id === lower || id === strippedExe))
                    || (name && name === strippedExe)) {
                return entry
            }
        }
        return null
    }

    // Returns { primary: string, fallbacks: string[] } for a running window.
    function specForWindow(appId, title) {
        const raw = _cleanName(appId)
        const lower = raw.toLowerCase()
        const entry = _lookupDesktopEntry(raw)
        const fallbacks = []

        if (lower === "obsidience.terminal") {
            fallbacks.push("org.contourterminal.Contour", "utilities-terminal")
        }

        const steamMatch = /^steam_app_(\d+)$/i.exec(raw)
        if (steamMatch) {
            fallbacks.push("steam_icon_" + steamMatch[1], "steam")
        }

        if (lower.startsWith("msedge-") || lower.startsWith("microsoft-edge")) {
            fallbacks.push("microsoft-edge")
        } else if (lower.startsWith("chrome-") || lower.startsWith("google-chrome")) {
            fallbacks.push("google-chrome")
        } else if (lower.startsWith("chromium")) {
            fallbacks.push("chromium")
        } else if (lower === "wow.exe" || lower.indexOf("warcraft") >= 0) {
            fallbacks.push("world-of-warcraft-forever", "world-of-warcraft", "applications-games")
        } else if (lower === "battle.net.exe") {
            fallbacks.push("FC6C_Battle.net.0", "applications-games")
        }

        if (raw) {
            fallbacks.push(raw)
            if (lower !== raw) {
                fallbacks.push(lower)
            }
            const dotParts = raw.split(".")
            if (dotParts.length > 1) {
                const tail = dotParts[dotParts.length - 1]
                if (tail && tail.toLowerCase() !== "exe") {
                    fallbacks.push(tail, tail.toLowerCase())
                }
            }
            if (lower.endsWith(".exe")) {
                fallbacks.push(lower.slice(0, -4))
            }
        }

        const entryIcon = entry ? _cleanName(entry.icon) : ""
        const primary = entryIcon || (fallbacks.length > 0 ? fallbacks[0] : "")
        return {
            "primary": primary,
            "fallbacks": _uniqueList(fallbacks.filter(v => v !== primary))
        }
    }

    function _themeUrl(name) {
        const clean = _cleanName(name)
        if (!clean) {
            return ""
        }
        if (clean.startsWith("file://") || clean.startsWith("image://")) {
            return clean
        }
        if (clean.startsWith("/")) {
            return "file://" + clean
        }
        const direct = Quickshell.iconPath(clean, true)
        if (direct !== "") {
            return direct
        }
        const lower = clean.toLowerCase()
        if (lower !== clean) {
            const lowerHit = Quickshell.iconPath(lower, true)
            if (lowerHit !== "") {
                return lowerHit
            }
        }
        return ""
    }

    function _enqueueDiskLookup(name) {
        const clean = _cleanName(name)
        if (!clean || clean.indexOf("/") >= 0 || clean.startsWith("file:")
                || clean.startsWith("image:")) {
            return
        }
        if (Object.prototype.hasOwnProperty.call(_diskCache, clean)) {
            return
        }
        if (_activeLookup === clean || _queue.indexOf(clean) >= 0) {
            return
        }
        _queue.push(clean)
        Qt.callLater(root._pumpQueue)
    }

    function _pumpQueue() {
        if (lookupProcess.running || _queue.length === 0) {
            return
        }
        const nextName = _queue.shift()
        _activeLookup = nextName
        lookupProcess._result = ""
        lookupProcess.command = ["/usr/bin/python3", "-c", _diskLookupScript, nextName]
        lookupProcess.running = true
    }

    // Synchronously resolves the best icon URL, falling back to a cached
    // filesystem lookup for icons installed after Quickshell booted.
    function resolveUrl(iconName, fallbackNames) {
        const candidates = _uniqueList(
            [iconName].concat(Array.isArray(fallbackNames) ? fallbackNames : [])
        )

        // Pass 1: fast synchronous Qt icon theme / absolute path check.
        for (let i = 0; i < candidates.length; i += 1) {
            const hit = _themeUrl(candidates[i])
            if (hit !== "") {
                return hit
            }
        }

        // Pass 2: check cached filesystem hits; enqueue uncached primary candidate.
        for (let i = 0; i < candidates.length; i += 1) {
            const name = candidates[i]
            if (Object.prototype.hasOwnProperty.call(_diskCache, name)) {
                if (_diskCache[name] !== "") {
                    return _diskCache[name]
                }
            } else {
                _enqueueDiskLookup(name)
            }
        }

        // Pass 3: clean freedesktop generic application fallback from active theme.
        const generic = Quickshell.iconPath("application-x-executable", true)
        return generic !== "" ? generic : ""
    }

    Process {
        id: lookupProcess

        property string _result: ""

        stdout: SplitParser {
            splitMarker: "\n"
            onRead: data => {
                const line = String(data || "").trim()
                if (line.startsWith("file://")) {
                    lookupProcess._result = line
                }
            }
        }

        onExited: () => {
            const lookedUp = root._activeLookup
            root._activeLookup = ""
            if (lookedUp !== "") {
                const nextCache = Object.assign({}, root._diskCache)
                nextCache[lookedUp] = lookupProcess._result
                root._diskCache = nextCache
                if (lookupProcess._result !== "") {
                    root.cacheRevision += 1
                }
            }
            root._pumpQueue()
        }
    }
}
