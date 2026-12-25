#!/usr/bin/env python3
"""Claude Usage Widget for Linux (GTK 3).

Small always-on-top desktop widget showing plan usage limits for several accounts:
Claude (via the Claude Code CLI login) and ChatGPT (Codex limits, via the Codex CLI login),
plus local Claude Code token counts.

Each account's login lives in its own config folder (CLAUDE_CONFIG_DIR / CODEX_HOME).
Tokens are only sent to their own provider (api.anthropic.com / platform.claude.com,
chatgpt.com / auth.openai.com). Expired access tokens are refreshed with the stored
refresh token and written back to that account's own login file.
"""
import base64
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Prefer X11/XWayland so "always on top" and window position work on GNOME Wayland.
# (Not passed on to the login terminal / browser it opens.)
_GDK_SET_BY_US = "GDK_BACKEND" not in os.environ
os.environ.setdefault("GDK_BACKEND", "x11,wayland")

# package manager -> install command and the packages providing GTK 3 + cairo for Python
PKG = [
    ("apt-get", ["apt-get", "install", "-y"], ["python3-gi", "python3-gi-cairo", "gir1.2-gtk-3.0"]),
    ("dnf", ["dnf", "install", "-y"], ["python3-gobject", "python3-cairo", "gtk3"]),
    ("zypper", ["zypper", "--non-interactive", "install"], ["python3-gobject", "python3-gobject-cairo", "typelib-1_0-Gtk-3_0"]),
    ("pacman", ["pacman", "-S", "--needed", "--noconfirm"], ["python-gobject", "python-cairo", "gtk3"]),
]
_pm = next((p for p in PKG if shutil.which(p[0])), PKG[0])
DEPS = _pm[2]


def _ensure_deps():
    """If GTK bindings are missing, offer to install them with a graphical password prompt."""
    try:
        import cairo  # noqa: F401
        import gi
        gi.require_foreign("cairo")   # python3-gi-cairo: without it GTK cannot hand drawing contexts to Python
        gi.require_version("Gtk", "3.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Gtk, PangoCairo  # noqa: F401
        return
    except Exception:
        pass
    msg = "Claude Usage Widget cần cài thêm thư viện: " + " ".join(DEPS) + "\n\nCài ngay? (sẽ hỏi mật khẩu)"
    ok = True
    if shutil.which("zenity"):
        ok = subprocess.call(["zenity", "--question", "--title=Claude Usage Widget", "--width=420", "--text=" + msg]) == 0
    if not ok:
        sys.exit(1)
    cmd = _pm[1] + DEPS
    rc = subprocess.call((["pkexec"] if shutil.which("pkexec") else ["sudo"]) + cmd)
    if rc != 0:
        err = "Không cài được thư viện. Hãy chạy trong Terminal:\n  sudo " + " ".join(cmd)
        if shutil.which("zenity"):
            subprocess.call(["zenity", "--error", "--title=Claude Usage Widget", "--text=" + err])
        print(err)
        sys.exit(1)
    os.execv(sys.executable, [sys.executable] + sys.argv)


_ensure_deps()

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402

# CLAUDE_USAGE_WIDGET_HOME points the whole widget at a fake home folder (testing only).
TEST_HOME = os.environ.get("CLAUDE_USAGE_WIDGET_HOME")
HOME = Path(TEST_HOME) if TEST_HOME else Path.home()
PROJECTS_DIR = HOME / ".claude" / "projects"
CFG_DIR = (HOME / "widget-data") if TEST_HOME else \
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "claude-usage-widget"
SETTINGS_FILE = CFG_DIR / "settings.json"
LEGACY_OFFICIAL_FILE = CFG_DIR / "official-usage.json"
LOCK_FILE = CFG_DIR / "widget.lock"

CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"   # Claude Code's public OAuth client
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"            # Codex CLI's public OAuth client
USER_AGENT = "claude-usage-widget/1.1"
FETCH_EVERY_SEC = 180
REFRESH_EVERY_SEC = 60
WIDTH = 330
SELF_PATH = os.path.abspath(sys.argv[0])
# version + GitHub repo: build.ps1 fills these in from version.json; the source itself keeps the
# placeholders, and then update checks are off
APP_VERSION = "@APP_VERSION@"
GITHUB_REPO = "@GITHUB_REPO@"
if APP_VERSION.startswith("@"):
    APP_VERSION, GITHUB_REPO = "0.0.0-dev", ""
APP_TITLE = "Claude Usage Widget"
UPDATE_ASSET = "ClaudeUsageWidget"                     # the Ubuntu file attached to each GitHub release
# the copy that runs and gets updated sits in a fixed place, so the downloaded / unzipped file
# can be moved or deleted afterwards
INSTALL_PATH = str((HOME / "installed" / UPDATE_ASSET) if TEST_HOME else
                   (Path.home() / ".local" / "share" / "claude-usage-widget" / UPDATE_ASSET))
UPDATE_STATE_FILE = CFG_DIR / "update.json"     # {"snoozeVersion": "1.2.0", "snoozeUntil": unix}
UPDATE_EVERY_SEC = 6 * 3600
# CLAUDE_USAGE_WIDGET_UPDATE_FEED = local JSON file used instead of the GitHub API (testing only, with the fake home)
UPDATE_FEED = os.environ.get("CLAUDE_USAGE_WIDGET_UPDATE_FEED") if TEST_HOME else None
# menus / autostart start the widget through python3, not the built-in x86-64 launcher, so they
# also work on ARM machines (where only "python3 ClaudeUsageWidget" can start it the first time)
PYTHON = shutil.which("python3") or "/usr/bin/python3"
APPS_ENTRY = Path.home() / ".local" / "share" / "applications" / "claude-usage-widget.desktop"
AUTOSTART_ENTRY = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart" / "claude-usage-widget.desktop"
ICON_FILE = Path.home() / ".local" / "share" / "icons" / "claude-usage-widget.svg"
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <rect x="2" y="2" width="60" height="60" rx="14" fill="#262624"/>
  <circle cx="32" cy="32" r="19" fill="none" stroke="#ffffff" stroke-opacity="0.2" stroke-width="6"/>
  <path d="M32 13 A19 19 0 1 1 13.9 37.9" fill="none" stroke="#4A8FE7" stroke-width="6" stroke-linecap="round"/>
  <circle cx="32" cy="32" r="5" fill="#D97757"/>
</svg>
"""
SCALES = [0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75]


WEEKLY_ALL = "Weekly · all models"
COLUMN_CHOICES = [0, 1, 2, 3, 4]   # "columns" setting: 0 = automatic
GRID_GAP = 16                      # gap between account columns (unscaled px)


def columns_text(c):
    return "Tự động" if c == 0 else f"{c} cột"


def auto_columns(n):
    """Automatic grid: 1 account -> 1 column, 2-4 -> 2, 5-9 -> 3, 10+ -> 4 (the top bar uses the same rule)."""
    return 1 if n <= 1 else 2 if n <= 4 else 3 if n <= 9 else 4


def scale_text(s):
    return f"{round(s * 100)}%" + (" (mặc định)" if abs(s - 1) < 0.001 else "")


# ======================================================================================
# GNOME Shell extension (top bar). GNOME 45+ (Ubuntu 24.04+). It only reads the files this
# widget writes in CFG_DIR, starts the widget hidden ("--background") when it is not running,
# and talks to it with signals: SIGUSR1 = show the window, SIGUSR2 = reload now.
# ======================================================================================
EXT_UUID = "claude-usage@claude-usage-widget"
EXT_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "gnome-shell" / "extensions" / EXT_UUID
EXT_FILES = {
    "metadata.json": json.dumps({
        "uuid": EXT_UUID,
        "name": "Claude Usage",
        "description": "Usage limits của Claude / ChatGPT trên thanh trên cùng (đi kèm Claude Usage Widget).",
        "shell-version": ["45", "46", "47", "48", "49"],
        "version": 1,
    }, ensure_ascii=False, indent=2) + "\n",
    "stylesheet.css": """.popup-menu-content.cuw-menu {
  background-color: transparent; border: none; box-shadow: none; color: #ffffff;
}
.cuw-menu .popup-menu-item, .cuw-menu .popup-inactive-menu-item { color: #ffffff; }
.cuw-menu .popup-menu-item:hover, .cuw-menu .popup-menu-item:focus,
.cuw-menu .popup-menu-item:active { background-color: rgba(255,255,255,0.10); color: #ffffff; }
.cuw-menu .popup-separator-menu-item-separator { background-color: rgba(255,255,255,0.12); }
.popup-menu-boxpointer.cuw-pointer {
  -arrow-border-radius: 14px; -arrow-background-color: rgba(38,38,36,0.97); -arrow-border-color: rgba(255,255,255,0.19);
  -arrow-border-width: 1px; color: #ffffff;
}
.cuw-pointer .popup-menu-content { background-color: transparent; border: none; box-shadow: none; }
.cuw-term {
  font-family: monospace; font-weight: bold; font-size: 0.85em; color: rgba(255,255,255,0.65);
  padding: 1px 6px; border-radius: 4px;
}
.cuw-term:hover { background-color: rgba(255,255,255,0.12); color: #ffffff; }
.cuw-icon { padding: 0; border-radius: 4px; background-color: transparent; }
.cuw-icon:hover { background-color: rgba(255,255,255,0.19); }
.cuw-icon:active { background-color: rgba(255,255,255,0.28); }
.cuw-pill-claude { color: #ffffff; background-color: #D97757; }
.cuw-pill-claude:hover { background-color: #E08A6E; }
.cuw-pill-codex { color: #ffffff; background-color: #10A37F; }
.cuw-pill-codex:hover { background-color: #1DBF95; }
.cuw-banner { background-color: rgba(74,143,231,0.20); }
.cuw-banner:hover { background-color: rgba(74,143,231,0.34); }
.cuw-panel { spacing: 4px; }
.cuw-ring-text { font-size: 8.5px; font-weight: bold; color: #ffffff; }
.cuw-name { font-size: 0.86em; margin-right: 6px; }
.cuw-card { spacing: 0; min-width: 320px; }
.cuw-title { color: rgba(255,255,255,0.65); font-size: 0.95em; }
.cuw-acc { spacing: 0; }
.cuw-acc-head { spacing: 6px; padding-bottom: 6px; }
.cuw-acc-name { font-weight: bold; color: #ffffff; }
.cuw-dim { font-size: 0.86em; color: rgba(255,255,255,0.55); }
.cuw-warn { font-size: 0.86em; color: #F2B84B; }
.cuw-err { font-size: 0.86em; color: #E5484D; }
.cuw-win { spacing: 5px; padding-bottom: 10px; }
.cuw-win-top { spacing: 8px; }
.cuw-win-label { font-weight: bold; color: #ffffff; }
.cuw-pct { color: rgba(255,255,255,0.7); }
.cuw-track { background-color: rgba(255,255,255,0.2); border-radius: 2px; }
.cuw-fill { border-radius: 2px; }
""",
    "extension.js": r"""import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import Cairo from 'cairo';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as Config from 'resource:///org/gnome/shell/misc/config.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const CFG = GLib.build_filenamev([GLib.get_user_config_dir(), 'claude-usage-widget']);
const VERSION = '@VERSION@';   // filled in by the widget; written to ext-loaded so it knows what GNOME runs
const BLUE = '#4A8FE7', YELLOW = '#F2B84B', RED = '#E5484D';
const RING = 22;
const SHELL_MAJOR = parseInt(Config.PACKAGE_VERSION, 10) || 0;

// ----- the popup looks like the expanded widget, at the widget's display size (settings.json "scale");
// accounts in a grid ("columns", same rule as the widget) -----
const W_CARD = 330, W_PAD = 16, W_GAP = 16;   // widget: WIDTH, padding, gap between grid columns
const C_TITLE = 'rgba(255,255,255,0.65)', C_DIM = 'rgba(255,255,255,0.5)', C_FAINT = 'rgba(255,255,255,0.4)';
const C_TEXT = 'rgba(255,255,255,0.8)', C_TRACK = 'rgba(255,255,255,0.2)', C_SEP = 'rgba(255,255,255,0.125)';
const C_ICON = 'rgba(255,255,255,0.7)';

function readLayout() {
    const s = readJson('settings.json') || {};
    const scale = Math.max(0.5, Math.min(2.5, Number(s.scale) || 1));
    const columns = [0, 1, 2, 3, 4].includes(s.columns) ? s.columns : 0;
    return {scale, columns};
}

// "Tự động": 1 account -> 1 column, 2-4 -> 2, 5-9 -> 3, 10+ -> 4 (same as the widget)
function autoColumns(n) {
    return n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : 4;
}

// actor width / height properties are physical px, CSS px are scaled by the shell: multiply sizes given
// to actors by this
function shellScale() {
    try {
        return St.ThemeContext.get_for_stage(global.stage).scale_factor || 1;
    } catch (e) {
        return 1;
    }
}

function readText(name) {
    try {
        const [ok, bytes] = GLib.file_get_contents(GLib.build_filenamev([CFG, name]));
        return ok ? new TextDecoder().decode(bytes).trim() : null;
    } catch (e) {
        return null;
    }
}

function readJson(name) {
    const t = readText(name);
    if (!t) return null;
    try { return JSON.parse(t); } catch (e) { return null; }
}

function pctColor(p) { return p >= 90 ? RED : p >= 75 ? YELLOW : BLUE; }

function hexRgb(h) {
    const n = parseInt(h.slice(1), 16);
    return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

function parseTime(s) {
    if (!s) return null;
    try { return GLib.DateTime.new_from_iso8601(s, null); } catch (e) { return null; }
}

// [percent, reset text]; a window whose reset time has passed counts as 0
function effective(w) {
    const pct = Number(w.percentUsed) || 0;
    const dt = parseTime(w.resetsAt);
    if (!dt) return [pct, ''];
    if (dt.compare(GLib.DateTime.new_now_utc()) <= 0) return [0, 'Đã reset'];
    return [pct, 'Reset ' + dt.to_local().format('%H:%M %d/%m')];
}

function ageText(iso) {
    const dt = parseTime(iso);
    if (!dt) return ['', 0];
    const s = GLib.DateTime.new_now_utc().difference(dt) / 1e6;
    let t;
    if (s < 60) t = 'vừa xong';
    else if (s < 3600) t = `${Math.floor(s / 60)} phút trước`;
    else if (s < 86400) t = `${Math.floor(s / 3600)} giờ trước`;
    else t = `${Math.floor(s / 86400)} ngày trước`;
    return [`${t} (${dt.to_local().format('%H:%M %d/%m')})`, s];
}

function loadAccounts() {
    const s = readJson('settings.json') || {};
    ringLimit = typeof s.ring_limit === 'string' ? s.ring_limit : '';
    const status = readJson('status.json') || {};
    const list = Array.isArray(s.accounts) ? s.accounts : [];
    const accounts = list.filter(a => a && a.Id).map(a => {
        let data = readJson(`official-${a.Id}.json`);
        if (!data && a.Id === 'claude-default') data = readJson('official-usage.json');
        const isCodex = a.Provider === 'codex';
        const provider = isCodex ? 'ChatGPT' : 'Claude';
        const email = data && data.email ? data.email : null;
        const name = a.Name || (email ? email.split('@')[0] : provider);
        return {id: a.Id, isCodex, provider, name, custom: !!a.Name, email, data, st: status[a.Id] || {}};
    });
    return [accounts, status._local || null];
}

// unused ChatGPT limit resets with their expiry: [text ('' = none), expires within 3 days]
function resetInfo(data) {
    let count = (data && data.resets) || 0;
    if (count <= 0) return ['', false];
    const now = Date.now();
    const all = (data.resetEnds || []).map(s => Date.parse(s)).filter(t => !isNaN(t));
    const ends = all.filter(t => t > now);
    count -= all.length - ends.length;
    if (count <= 0) return ['', false];
    const two = n => String(n).padStart(2, '0');
    const when = t => {
        const d = new Date(t);
        return `${two(d.getDate())}/${two(d.getMonth() + 1)} ${two(d.getHours())}:${two(d.getMinutes())}`;
    };
    let text = `↻ ${count} lượt reset`, soon = false;
    if (ends.length) {
        soon = ends[0] - now < 3 * 86400000;
        text += ` · hết hạn ${ends.slice(0, 3).map(when).join(', ')}${ends.length > 3 ? ', …' : ''}`;
    }
    return [text, soon];
}

// limit chosen in the widget's settings for Claude accounts ('' = Weekly · all models, 'max' = highest)
let ringLimit = '';

// Claude: the chosen limit (missing on this account: Weekly · all models, else the highest);
// ChatGPT: its highest limit. null = no data.
function panelValue(acc) {
    const wins = (acc.data && acc.data.windows) || [];
    if (!wins.length) return null;
    const want = acc.isCodex ? 'max' : (ringLimit || 'Weekly · all models');
    let max = 0, chosen = null, all = null;
    for (const w of wins) {
        const [p] = effective(w);
        max = Math.max(max, p);
        if (w.label === want) chosen = p;
        if (w.label === 'Weekly · all models') all = p;
    }
    return chosen !== null ? chosen : (all !== null && want !== 'max' ? all : max);
}

function shortName(a) {
    const s = a.name || a.provider;
    return s.length <= 12 ? s : s.slice(0, 11) + '…';
}

// the same ring as the widget's collapsed mode: track, coloured arc, number inside
function makeRing(pct) {
    const box = new St.Widget({
        layout_manager: new Clutter.BinLayout(),
        width: RING, height: RING, y_align: Clutter.ActorAlign.CENTER,
    });
    const area = new St.DrawingArea({width: RING, height: RING});
    area.connect('repaint', a => {
        const cr = a.get_context();
        const [w, h] = a.get_surface_size();
        const size = Math.min(w, h), st = size * 0.12;
        const r = (size - st) / 2, cx = w / 2, cy = h / 2;
        cr.setLineWidth(st);
        cr.setSourceRGBA(1, 1, 1, 0.2);
        cr.arc(cx, cy, r, 0, 2 * Math.PI);
        cr.stroke();
        const p = Math.max(0, Math.min(100, pct === null ? 0 : pct));
        if (p > 0) {
            const [rr, gg, bb] = hexRgb(pctColor(p));
            cr.setSourceRGBA(rr, gg, bb, 1);
            cr.setLineCap(Cairo.LineCap.ROUND);
            cr.newSubPath();
            cr.arc(cx, cy, r, -Math.PI / 2, -Math.PI / 2 + p / 100 * 2 * Math.PI);
            cr.stroke();
        }
        cr.$dispose();
    });
    box.add_child(area);
    box.add_child(new St.Label({
        text: pct === null ? '–' : `${Math.round(pct)}`, style_class: 'cuw-ring-text',
        x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
    }));
    return box;
}

function label(text, cls, extra = {}) {
    return new St.Label({text, style_class: cls, y_align: Clutter.ActorAlign.CENTER, ...extra});
}

const Indicator = GObject.registerClass(
class ClaudeUsageIndicator extends PanelMenu.Button {
    _init(ext) {
        super._init(0.5, 'Claude Usage', false);   // popup centred under the icon
        this._ext = ext;
        this._accounts = [];
        this._local = null;
        this._S = 1;
        this._sf = 1;
        this._box = new St.BoxLayout({style_class: 'panel-status-menu-box cuw-panel'});
        this.add_child(this._box);
        // the widget's own dark card, whatever the system theme (Ubuntu's popups are light)
        this.menu.box.add_style_class_name('cuw-menu');
        // one rounded card only: the outer box pointer paints it, the inner box stays transparent;
        // no theme padding either: the content carries the widget's own padding
        this.menu.box.set_style('background-color: transparent; border: none; box-shadow: none; color: #ffffff; padding: 0;');
        // some themes (Yaru) paint the popup on the outer box pointer instead
        this.menu.actor.add_style_class_name('cuw-pointer');
        this.menu.actor.set_style('-arrow-border-radius: 14px; -arrow-background-color: rgba(38,38,36,0.97); ' +
            '-arrow-border-color: rgba(255,255,255,0.19); -arrow-border-width: 1px; color: #ffffff;');
        this.menu.connect('open-state-changed', (_m, open) => {
            if (open) {
                this.refresh();
                this._buildMenu();
            }
        });
        this.refresh();
    }

    refresh() {
        [this._accounts, this._local] = loadAccounts();
        this._box.destroy_all_children();
        if (!this._accounts.length)
            this._box.add_child(label('Usage', 'cuw-name'));
        for (const a of this._accounts) {
            this._box.add_child(makeRing(panelValue(a)));
            const n = label(shortName(a), 'cuw-name');
            n.set_style(`color: ${a.isCodex ? '#6FD3B4' : '#EBA58E'};`);
            this._box.add_child(n);
        }
        // a menu must have items, or the panel button does not open it; never rebuild under the
        // pointer (the open handler rebuilds it on every open anyway)
        if (!this.menu.isOpen || this.menu.isEmpty()) this._buildMenu();
    }

    // widget px (at 100 %) -> popup px at the widget's display size
    // CSS only (the shell scales CSS px itself)
    _px(n) {
        return Math.round(n * this._S * 100) / 100;
    }

    // widget px (at 100 %) -> actor width / height (physical px)
    _dim(n) {
        return Math.round(n * this._S * this._sf);
    }

    // logical px (as from _px) -> actor width / height (physical px)
    _phys(v) {
        return Math.round(v * this._sf);
    }

    _text(text, size, color, opts = {}) {
        const l = new St.Label({text, y_align: Clutter.ActorAlign.CENTER, x_expand: !!opts.expand});
        if (opts.width) l.width = this._phys(opts.width);
        if (opts.wrap) {
            l.clutter_text.line_wrap = true;
            l.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        }
        l.set_style(`font-size: ${this._px(size)}px; color: ${color};${opts.bold ? ' font-weight: bold;' : ''}${opts.style || ''}`);
        return l;
    }

    // what = command for the widget ('' = show it): close the popup first, like the widget's own buttons
    _run(what) {
        this.menu.close();
        this._ext.openWidget(what);
    }

    // small square icon button like the widget's header buttons: an explicit size (a symbol the
    // font lacks must not shrink the click target), reacts to the primary button only.
    // "icon:<name>": a symbolic theme icon (same size and baseline for every button); else text
    _icon(glyph, size, onClick, color = C_ICON, tip = '') {
        const s = this._px(20);
        const b = new St.Button({
            style_class: 'cuw-icon', reactive: true, can_focus: true, track_hover: true,
            button_mask: St.ButtonMask.ONE, y_align: Clutter.ActorAlign.CENTER,
        });
        b.set_style(`width: ${s}px; height: ${s}px; min-width: ${s}px; min-height: ${s}px; ` +
            `padding: 0; border-radius: ${this._px(4)}px;`);
        let l;
        if (glyph.startsWith('icon:')) {
            l = new St.Icon({
                icon_name: glyph.slice(5), icon_size: Math.round(this._S * (size + 3)),
                x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
                x_expand: true, y_expand: true,
            });
            l.set_style(`color: ${color};`);
        } else {
            l = new St.Label({
                text: glyph, x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
                x_expand: true, y_expand: true,
            });
            l.set_style(`font-size: ${this._px(size)}px; color: ${color};`);
        }
        b.set_child(l);
        b._cuwTip = tip;
        if (tip) b.accessible_name = tip;
        b.connect('clicked', () => {
            try {
                onClick();
            } catch (e) {
                console.error(`Claude Usage: ${e}`);
            }
        });
        return b;
    }

    _link(child, onClick, cls) {
        const b = new St.Button({
            child, style_class: cls, reactive: true, can_focus: true, track_hover: true,
            button_mask: St.ButtonMask.ONE, x_align: Clutter.ActorAlign.START,
        });
        b.connect('clicked', () => onClick());
        return b;
    }

    _pill(text, onClick, cls) {
        const P = n => this._px(n);
        const b = this._link(this._text(text, 12, '#ffffff', {bold: true}), onClick, cls);
        b.set_style(`padding: ${P(6)}px ${P(12)}px; border-radius: ${P(6)}px; margin-top: ${P(8)}px;`);
        return b;
    }

    _header(width, stj) {
        const title0 = 'Plan usage limits';
        const head = new St.BoxLayout({width: this._phys(width), style: `spacing: ${this._px(4)}px; margin-bottom: ${this._px(12)}px;`});
        const title = this._text(title0, 12.5, C_TITLE, {expand: true});
        head.add_child(title);
        const ver = stj._version ? `Phiên bản ${stj._version}` : 'Phiên bản';
        // ⬆ blue when a new version is known; otherwise it checks for one (widget command "update")
        const buttons = [
            this._icon('icon:go-up-symbolic', 12, () => this._run('update'), stj._update ? BLUE : C_ICON,
                stj._update ? `Cập nhật lên ${stj._update}` : `${ver} · Kiểm tra cập nhật`),
            this._icon('icon:emblem-system-symbolic', 12, () => this._run('settings'), C_ICON, 'Cài đặt tài khoản'),
            this._icon('icon:view-refresh-symbolic', 12, () => {
                this.menu.close();
                this._ext.signalWidget('USR2');
            }, C_ICON, 'Tải lại limit ngay'),
            this._icon('icon:window-restore-symbolic', 12, () => this._run(''), C_ICON, 'Mở widget'),
        ];
        // the shell has no tooltips for menu content: the title shows the hovered button's hint
        for (const b of buttons) {
            b.connect('notify::hover', () => {
                title.text = b.hover && b._cuwTip ? b._cuwTip : title0;
            });
            head.add_child(b);
        }
        return head;
    }

    _banner(version, width) {
        const P = n => this._px(n);
        const l = this._text(`⬆ Có bản mới ${version} — Cập nhật`, 11.5, '#ffffff', {bold: true});
        const b = this._link(l, () => this._run('update'), 'cuw-banner');
        b.set_style(`width: ${width}px; padding: ${P(5)}px ${P(10)}px; border-radius: ${P(7)}px; margin-bottom: ${P(10)}px;`);
        return b;
    }

    _bar(w, CW) {
        const P = n => this._px(n);
        const [pct, reset] = effective(w);
        const col = new St.BoxLayout({vertical: true, width: this._phys(CW), style: `margin-bottom: ${P(12)}px;`});
        const top = new St.BoxLayout({style: `spacing: ${P(8)}px;`});
        top.add_child(this._text(w.label || '', 12.5, '#ffffff', {bold: true, expand: true}));
        if (reset) top.add_child(this._text(reset, 11, C_DIM));
        top.add_child(this._text(`${Math.round(pct)}%`, 12, C_TITLE));
        col.add_child(top);
        const h = Math.max(2, this._dim(4)), tw = this._phys(CW);
        const track = new St.Widget({width: tw, height: h});
        track.set_style(`background-color: ${C_TRACK}; border-radius: ${P(2)}px; margin-top: ${P(5)}px;`);
        const fillW = Math.round(tw * Math.max(0, Math.min(100, pct)) / 100);
        if (fillW >= h) {
            const fill = new St.Widget({width: fillW, height: h});
            fill.set_style(`background-color: ${pctColor(pct)}; border-radius: ${P(2)}px;`);
            track.add_child(fill);
        }
        col.add_child(track);
        return col;
    }

    // status line, same wording and colours as the widget
    _status(a) {
        if (a.st.needLogin) return ['Chưa đăng nhập', YELLOW];
        if (a.st.error) return [`Lỗi tải limit: ${a.st.error}`, RED];
        if (!a.data) return ['Chưa có số liệu', C_FAINT];
        const [t, age] = ageText(a.data.fetchedAt);
        if (!t) return ['Chưa có số liệu', C_FAINT];
        return [`Cập nhật ${t}`, age >= 900 ? YELLOW : C_FAINT];
    }

    _accountCard(a, CW) {
        const P = n => this._px(n);
        const box = new St.BoxLayout({vertical: true, width: this._phys(CW), y_align: Clutter.ActorAlign.START});

        // ● name  sub …… email  >_
        const head = new St.BoxLayout({width: this._phys(CW), style: `spacing: ${P(6)}px; margin-bottom: ${P(9)}px;`});
        const dot = new St.Widget({width: this._dim(8), height: this._dim(8), y_align: Clutter.ActorAlign.CENTER});
        dot.set_style(`background-color: ${a.isCodex ? '#10A37F' : '#D97757'}; border-radius: ${P(4)}px;`);
        head.add_child(dot);
        head.add_child(this._text(a.name, 12, '#ffffff', {bold: true, style: ` max-width: ${P(150)}px;`}));
        const sub = `${a.custom ? a.provider + ' ' : ''}${(a.data && a.data.plan) || ''}`.trim();
        head.add_child(this._text(sub, 11, C_DIM, {expand: true}));
        const email = a.email || (a.st.needLogin ? 'chưa đăng nhập' : '');
        if (email) head.add_child(this._text(email, 10.5, C_DIM, {style: ` max-width: ${P(160)}px;`}));
        head.add_child(this._icon('icon:utilities-terminal-symbolic', 11, () => this._run(`term:${a.id}`), C_ICON,
            `Mở terminal ${a.isCodex ? 'Codex' : 'Claude Code'} bằng tài khoản này`));
        box.add_child(head);

        for (const w of (a.data && a.data.windows) || []) box.add_child(this._bar(w, CW));

        const [resets, soon] = resetInfo(a.data);
        if (resets) {
            const line = this._text(resets, 11, soon ? YELLOW : '#6FD3B4', {wrap: true, width: CW});
            line.reactive = true;
            line.connect('button-release-event', () => {
                Gio.AppInfo.launch_default_for_uri('https://chatgpt.com/codex/settings/usage', null);
                this.menu.close();
                return Clutter.EVENT_STOP;
            });
            box.add_child(line);
        }

        const [note, color] = this._status(a);
        box.add_child(this._text(note, 10, color, {wrap: !!a.st.error, width: CW}));
        if (a.st.needLogin) {
            const pill = this._pill(a.isCodex ? 'Đăng nhập ChatGPT' : 'Đăng nhập Claude',
                () => this._run(`login:${a.id}`), a.isCodex ? 'cuw-pill-codex' : 'cuw-pill-claude');
            pill.x_align = Clutter.ActorAlign.START;
            box.add_child(pill);
        }
        return box;
    }

    _sep(width, top, bottom) {
        const sep = new St.Widget({width: this._phys(width), height: Math.max(1, Math.round(this._sf))});
        sep.set_style(`background-color: ${C_SEP}; margin-top: ${this._px(top)}px; margin-bottom: ${this._px(bottom)}px;`);
        return sep;
    }

    _buildMenu() {
        this.menu.removeAll();
        const lay = readLayout();
        this._S = lay.scale;
        this._sf = shellScale();
        const P = n => this._px(n);
        const stj = readJson('status.json') || {};
        const n = this._accounts.length;
        const CW = P(W_CARD - 2 * W_PAD), G = P(W_GAP), pad = P(W_PAD);

        let availW = 1600, availH = 900;
        try {
            const wa = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
            availW = wa.width / this._sf;   // logical px, like CW / G / pad
            availH = wa.height / this._sf;
        } catch (e) {
            console.error(`Claude Usage: ${e}`);
        }
        let cols = lay.columns || autoColumns(n);
        const fit = Math.floor((availW * 0.95 - 2 * pad + G) / (CW + G));
        cols = Math.max(1, Math.min(cols, Math.max(1, n), Math.max(1, fit)));
        const inner = cols * CW + (cols - 1) * G;

        const root = new St.BoxLayout({vertical: true, style: `padding: ${P(12)}px ${pad}px ${P(12)}px ${pad}px;`});
        root.add_child(this._header(inner, stj));
        if (stj._update) root.add_child(this._banner(stj._update, inner));
        if (!n) {
            root.add_child(this._text('Chưa theo dõi tài khoản nào.', 12, C_TITLE, {width: inner}));
            const pill = this._pill('+ Thêm tài khoản', () => this._run('settings'), 'cuw-pill-claude');
            pill.x_align = Clutter.ActorAlign.START;
            root.add_child(pill);
        } else {
            const grid = new St.BoxLayout({vertical: true, width: this._phys(inner)});
            for (let i = 0; i < n; i += cols) {
                if (i > 0) grid.add_child(this._sep(inner, 8, 12));
                const row = new St.BoxLayout({style: `spacing: ${G}px;`});
                for (const a of this._accounts.slice(i, i + cols)) row.add_child(this._accountCard(a, CW));
                grid.add_child(row);
            }
            // a grid taller than the screen scrolls; the header and the token line stay put
            const scroll = new St.ScrollView({
                hscrollbar_policy: St.PolicyType.NEVER, vscrollbar_policy: St.PolicyType.AUTOMATIC,
                overlay_scrollbars: true,
            });
            scroll.set_style(`max-height: ${Math.max(P(200), Math.floor(availH * 0.88 - P(120)))}px;`);
            // GNOME 45: St.ScrollView is still an St.Bin there, so set_child exists but is the wrong call
            if (SHELL_MAJOR >= 46) scroll.set_child(grid);
            else scroll.add_actor(grid);
            root.add_child(scroll);
        }

        // Claude Code tokens on this machine: full width under the grid, as in the widget
        if (this._local) {
            root.add_child(this._sep(inner, 6, 8));
            root.add_child(this._text('Token Claude Code trên máy này', 10, C_DIM, {width: inner}));
            root.add_child(this._text(this._local, 11, C_TEXT, {width: inner, style: ` margin-top: ${P(2)}px;`}));
        }

        const item = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        if ('HIDDEN' in PopupMenu.Ornament) item.setOrnament(PopupMenu.Ornament.HIDDEN);
        item.set_style('padding: 0; spacing: 0;');
        item.add_child(root);
        this.menu.addMenuItem(item);
    }
});

export default class ClaudeUsageExtension extends Extension {
    enable() {
        try {
            GLib.mkdir_with_parents(CFG, 0o755);
            GLib.file_set_contents(GLib.build_filenamev([CFG, 'ext-loaded']), VERSION);
        } catch (e) {
            console.error(`Claude Usage: ${e}`);
        }
        this._lastSpawn = -Infinity;
        this._indicator = new Indicator(this);
        Main.panel.addToStatusArea(this.uuid, this._indicator, 0, 'right');
        this._ensureRunning();
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 20, () => {
            try {
                this._indicator.refresh();
                this._ensureRunning();
            } catch (e) {
                console.error(`Claude Usage: ${e}`);
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timer) {
            GLib.source_remove(this._timer);
            this._timer = 0;
        }
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }

    // pid of the running widget (it writes its pid into widget.lock), or 0.
    // The process must really be the widget: never signal a process that reused an old pid.
    _pid() {
        const pid = parseInt(readText('widget.lock') || '', 10);
        const exe = readText('launcher');
        if (!pid || !exe) return 0;
        try {
            const [ok, bytes] = GLib.file_get_contents(`/proc/${pid}/cmdline`);
            if (!ok) return 0;
            const args = new TextDecoder().decode(bytes).split('\0');
            const base = GLib.path_get_basename(exe);
            return args.some(a => a === exe || GLib.path_get_basename(a) === base) ? pid : 0;
        } catch (e) {
            return 0;
        }
    }

    _spawn(args) {
        const exe = readText('launcher');
        if (!exe || !GLib.file_test(exe, GLib.FileTest.EXISTS)) return false;
        // through python3, so it also starts on machines the built-in x86-64 launcher cannot run on (ARM)
        const py = GLib.find_program_in_path('python3') || '/usr/bin/python3';
        try {
            Gio.Subprocess.new([py, exe, ...args], Gio.SubprocessFlags.NONE);
            return true;
        } catch (e) {
            console.error(`Claude Usage: cannot start widget: ${e}`);
            return false;
        }
    }

    // keep the widget running hidden, so the numbers stay up to date (at most one try a minute)
    _ensureRunning() {
        if (this._pid()) return;
        if (readText('stopped') !== null) return;   // the user chose "Thoát"
        const now = GLib.get_monotonic_time();
        if (now - this._lastSpawn < 60 * 1e6) return;
        this._lastSpawn = now;
        this._spawn(['--background']);
    }

    signalWidget(sig) {
        const pid = this._pid();
        if (!pid) return false;
        try {
            GLib.spawn_command_line_async(`kill -${sig} ${pid}`);
            return true;
        } catch (e) {
            return false;
        }
    }

    // what = 'settings' opens the account settings window, 'term:<id>' a terminal for that
    // account; otherwise the widget itself
    openWidget(what = '') {
        try {
            GLib.file_set_contents(GLib.build_filenamev([CFG, 'command']), what);
        } catch (e) {
            console.error(`Claude Usage: ${e}`);
        }
        if (!this.signalWidget('USR1')) this._spawn(what ? [`--${what}`] : []);
    }
}
""",
}


EXT_VERSION = hashlib.sha1(json.dumps(EXT_FILES, sort_keys=True).encode("utf-8")).hexdigest()[:12]
EXT_FILES["extension.js"] = EXT_FILES["extension.js"].replace("@VERSION@", EXT_VERSION)


def gnome_shell_major():
    try:
        out = subprocess.run(["gnome-shell", "--version"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"(\d+)", out or "")
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def shell_settings():
    src = Gio.SettingsSchemaSource.get_default()
    if src is None or src.lookup("org.gnome.shell", True) is None:
        return None
    return Gio.Settings.new("org.gnome.shell")


def write_extension_files():
    EXT_DIR.mkdir(parents=True, exist_ok=True)
    for name, content in EXT_FILES.items():
        p = EXT_DIR / name
        try:
            if p.exists() and p.read_text(encoding="utf-8") == content:
                continue
        except Exception:
            pass
        p.write_text(content, encoding="utf-8")


def top_bar_enabled():
    s = shell_settings()
    return bool(s) and EXT_DIR.exists() and EXT_UUID in s.get_strv("enabled-extensions")


def top_bar_running():
    """True only if GNOME has actually loaded the extension (state ENABLED), e.g. not before re-login."""
    if not top_bar_enabled():
        return False
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, "org.gnome.Shell.Extensions",
            "/org/gnome/Shell/Extensions", "org.gnome.Shell.Extensions", None)
        info = proxy.call_sync("GetExtensionInfo", GLib.Variant("(s)", (EXT_UUID,)),
                               Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
        return info.get("state") == 1
    except Exception:
        return False


def raise_window(w):
    """Bring a window up front and focus it. Opened from the top bar while the widget runs hidden,
    GNOME (X11) would otherwise keep it behind the active window: the widget has no recent user
    input, so its focus request looks stale. Asking with the X server's current time fixes that."""
    if w is None:
        return False
    try:
        w.show()
        ts = 0
        gw = w.get_window()
        if gw is not None and type(gw).__name__.startswith("X11"):
            try:
                gi.require_version("GdkX11", "3.0")
                from gi.repository import GdkX11
                ts = GdkX11.x11_get_server_time(gw)
            except Exception:
                ts = 0
        if ts:
            w.present_with_time(ts)
        else:
            w.present()
    except Exception:
        pass
    return False


def no_wheel_values(root):
    """GTK changes a number box / drop-down when the mouse wheel passes over it. In the settings
    window the wheel must scroll the window instead: skip the control's own handler and let the
    event go on to the scrolled window around it."""
    def stop(w, _ev):
        w.stop_emission_by_name("scroll-event")
        return False

    def walk(w):
        if isinstance(w, (Gtk.SpinButton, Gtk.ComboBox)) and not getattr(w, "_no_wheel", False):
            w._no_wheel = True
            w.connect("scroll-event", stop)
        if isinstance(w, Gtk.Container):
            for c in w.get_children():
                walk(c)
    if root is not None:
        walk(root)

def work_area_height():
    """Usable height of the primary monitor (without the top bar / dock), in GTK pixels."""
    try:
        disp = Gdk.Display.get_default()
        mon = disp.get_primary_monitor() or disp.get_monitor(0)
        return mon.get_workarea().height
    except Exception:
        return 700


def smooth_wheel(sw, step=56):
    """GTK 3 moves a scrolled area by one big jump per mouse-wheel notch. Glide there instead
    (about 0.14 s, ease-out); quick notches add up. Touchpads already scroll smoothly: left to GTK."""
    st = {"target": None, "start": 0.0, "t0": 0, "tick": 0}

    def tick(_w, _clock):
        adj = sw.get_vadjustment()
        t = min(1.0, (GLib.get_monotonic_time() - st["t0"]) / 140000)
        e = 1 - (1 - t) ** 3
        adj.set_value(st["start"] + (st["target"] - st["start"]) * e)
        if t >= 1:
            st["target"], st["tick"] = None, 0
            return False
        return True

    def on_scroll(_w, ev):
        dev = ev.get_source_device()
        if dev is not None and dev.get_source() == Gdk.InputSource.TOUCHPAD:
            return False
        if ev.direction == Gdk.ScrollDirection.UP:
            d = -step
        elif ev.direction == Gdk.ScrollDirection.DOWN:
            d = step
        elif ev.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = ev.get_scroll_deltas()
            if not ok or dy == 0:
                return False
            d = dy * step
        else:
            return False
        # X11 can report one notch twice (a smooth and an emulated step, same timestamp)
        if ev.time and ev.time == st.get("time"):
            return True
        st["time"] = ev.time
        adj = sw.get_vadjustment()
        hi = adj.get_upper() - adj.get_page_size()
        if hi <= adj.get_lower():
            return False   # nothing to scroll
        base = st["target"] if st["target"] is not None else adj.get_value()
        st["target"] = max(adj.get_lower(), min(hi, base + d))
        st["start"], st["t0"] = adj.get_value(), GLib.get_monotonic_time()
        if not st["tick"]:
            st["tick"] = sw.add_tick_callback(tick)
        return True

    sw.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
    sw.connect("scroll-event", on_scroll)
    return sw

def raise_new_windows(before):
    for w in Gtk.Window.list_toplevels():
        if (w.get_visible() and id(w) not in before
                and w.get_window_type() == Gtk.WindowType.TOPLEVEL):
            raise_window(w)
    return False


def top_bar_error():
    """The error GNOME recorded when loading the extension (state ERROR), or ""."""
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, "org.gnome.Shell.Extensions",
            "/org/gnome/Shell/Extensions", "org.gnome.Shell.Extensions", None)
        info = proxy.call_sync("GetExtensionInfo", GLib.Variant("(s)", (EXT_UUID,)),
                               Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
        return str(info.get("error") or "") if info.get("state") == 3 else ""
    except Exception:
        return ""


# shared by Claude Usage Widget and Server Monitor Widget: when one restarted GNOME Shell
SHELL_RESTART_STAMP = Path.home() / ".cache" / "gnome-widgets-shell-restart"

# ---- Wayland -> X11 -------------------------------------------------------------------------
# On Wayland GNOME cannot reload the top-bar code without a re-login, and windows cannot place
# themselves (dragging / keep-on-screen). Switch this user's login session to X11 once, through
# AccountsService (the same setting as the gear on the login screen: no password, only this
# user), then offer to log out. Shared by both widgets, so only the first one asks.
X11_SWITCH_STAMP = Path.home() / ".cache" / "gnome-widgets-x11-switched"


def xorg_session_name():
    for name in ("ubuntu-xorg", "gnome-xorg"):
        for d in ("/usr/share/xsessions", "/usr/local/share/xsessions"):
            if os.path.exists(os.path.join(d, name + ".desktop")):
                return name
    return None


def switch_login_to_x11():
    """Returns None on success, else an error message."""
    name = xorg_session_name()
    if not name:
        return "máy này không có phiên X11 (Xorg)"
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        path = bus.call_sync("org.freedesktop.Accounts", "/org/freedesktop/Accounts", "org.freedesktop.Accounts",
                             "FindUserById", GLib.Variant("(x)", (os.getuid(),)), GLib.VariantType("(o)"),
                             Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
    except Exception as e:
        return f"không gọi được AccountsService ({e})"
    ok, err = False, ""
    for method, value in (("SetSession", name), ("SetSessionType", "x11"), ("SetXSession", name)):
        try:
            bus.call_sync("org.freedesktop.Accounts", path, "org.freedesktop.Accounts.User", method,
                          GLib.Variant("(s)", (value,)), None,
                          Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, 60000, None)
            if method != "SetSessionType":
                ok = True
        except Exception as e:
            err = str(e)
    return None if ok else f"không đổi được phiên đăng nhập ({err})"


def maybe_switch_to_x11(w):
    if TEST_HOME or os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland":
        return False
    if X11_SWITCH_STAMP.exists():
        return False   # done once already (or the user went back to Wayland on purpose)
    if switch_login_to_x11():
        return False   # no X11 session on this machine: the widget still works on Wayland
    try:
        X11_SWITCH_STAMP.parent.mkdir(parents=True, exist_ok=True)
        X11_SWITCH_STAMP.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass
    d = Gtk.MessageDialog(transient_for=w.dialog_parent(), modal=True, message_type=Gtk.MessageType.INFO,
                          buttons=Gtk.ButtonsType.NONE,
                          text="Đã chuyển máy sang phiên X11 để widget và thanh trên cùng chạy đầy đủ.")
    d.format_secondary_text("Thay đổi có hiệu lực sau khi đăng xuất rồi đăng nhập lại. "
                            "GNOME sẽ hỏi xác nhận trước khi đăng xuất, kịp lưu việc đang làm.")
    d.add_buttons("Để sau", Gtk.ResponseType.CANCEL, "Đăng xuất ngay", Gtk.ResponseType.OK)
    d.set_default_response(Gtk.ResponseType.OK)
    d.set_keep_above(True)
    d.set_position(Gtk.WindowPosition.CENTER)
    d.connect("map", lambda x: GLib.idle_add(raise_window, x))
    resp = d.run()
    d.destroy()
    if resp == Gtk.ResponseType.OK:
        try:
            subprocess.Popen(["gnome-session-quit", "--logout"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    return False


def set_top_bar(on):
    """Returns None on success, else an error message."""
    s = shell_settings()
    if s is None:
        return "Không tìm thấy GNOME Shell trên máy này."
    if on:
        if gnome_shell_major() < 45:
            return "Cần Ubuntu 24.04 trở lên (GNOME 45+)."
        if s.get_boolean("disable-user-extensions"):
            return ("Tiện ích GNOME đang bị tắt chung trên máy. Mở app Extensions (Tiện ích mở rộng), "
                    "bật công tắc trên cùng rồi thử lại.")
        write_extension_files()
        enabled = [u for u in s.get_strv("enabled-extensions") if u != EXT_UUID] + [EXT_UUID]
        s.set_strv("enabled-extensions", enabled)
        s.set_strv("disabled-extensions", [u for u in s.get_strv("disabled-extensions") if u != EXT_UUID])
    else:
        s.set_strv("enabled-extensions", [u for u in s.get_strv("enabled-extensions") if u != EXT_UUID])
    Gio.Settings.sync()
    return None


def top_bar_needs_reload():
    """Enabled, but GNOME has not loaded this version of the extension: first install, or the
    widget was updated (GNOME keeps running the old code until the shell restarts). The extension
    writes its VERSION into ext-loaded whenever GNOME enables it."""
    if not top_bar_enabled():
        return False
    try:
        loaded = (CFG_DIR / "ext-loaded").read_text(encoding="utf-8").strip()
    except OSError:
        loaded = ""
    return loaded != EXT_VERSION


def restart_gnome_shell():
    """X11 only. GNOME Shell loads new extension code only when it restarts; on X11 that is
    Alt+F2, r, Enter (windows stay open). Sends exactly those keys with XTest, but types "r"
    only once the shell's run dialog holds the keyboard, so nothing lands in another window.
    Returns None on success, else an error message."""
    if os.environ.get("XDG_SESSION_TYPE", "").lower() != "x11":
        return "wayland"
    # the run dialog must exist and still be on Alt+F2, or the keys would do something else
    src = Gio.SettingsSchemaSource.get_default()
    if src and src.lookup("org.gnome.desktop.lockdown", True) and \
            Gio.Settings.new("org.gnome.desktop.lockdown").get_boolean("disable-command-line"):
        return "hộp thoại Alt+F2 bị tắt trên máy này"
    if src and src.lookup("org.gnome.desktop.wm.keybindings", True):
        keys = Gio.Settings.new("org.gnome.desktop.wm.keybindings").get_strv("panel-run-dialog")
        if not any(k.replace(" ", "").lower() in ("<alt>f2", "<mod1>f2") for k in keys):
            return "phím tắt Alt+F2 đã bị đổi"
    import ctypes
    import ctypes.util
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xt = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
    except OSError:
        return "thiếu thư viện X11/XTest"
    vp, ul = ctypes.c_void_p, ctypes.c_ulong
    x11.XOpenDisplay.restype, x11.XOpenDisplay.argtypes = vp, [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype, x11.XDefaultRootWindow.argtypes = ul, [vp]
    x11.XKeysymToKeycode.restype, x11.XKeysymToKeycode.argtypes = ctypes.c_ubyte, [vp, ul]
    x11.XGrabKeyboard.restype = ctypes.c_int
    x11.XGrabKeyboard.argtypes = [vp, ul, ctypes.c_int, ctypes.c_int, ctypes.c_int, ul]
    x11.XUngrabKeyboard.argtypes = [vp, ul]
    x11.XSync.argtypes = [vp, ctypes.c_int]
    x11.XCloseDisplay.argtypes = [vp]
    xt.XTestFakeKeyEvent.argtypes = [vp, ctypes.c_uint, ctypes.c_int, ul]
    d = x11.XOpenDisplay(None)
    if not d:
        return "không mở được màn hình X11"
    try:
        root = x11.XDefaultRootWindow(d)
        ALT_L, F2, KEY_R, RETURN = 0xFFE9, 0xFFBF, 0x72, 0xFF0D
        codes = {s: x11.XKeysymToKeycode(d, s) for s in (ALT_L, F2, KEY_R, RETURN)}
        if not all(codes.values()):
            return "bàn phím hiện tại thiếu phím cần dùng"   # keycode 0 would be an X error

        def key(sym, down):
            xt.XTestFakeKeyEvent(d, codes[sym], 1 if down else 0, 0)
            x11.XSync(d, 0)

        def tap(sym):
            key(sym, True)
            key(sym, False)

        def shell_has_keyboard():
            # a modal GNOME dialog grabs the keyboard, so our own grab attempt fails
            r = x11.XGrabKeyboard(d, root, 0, 1, 1, 0)
            if r == 0:
                x11.XUngrabKeyboard(d, 0)
                x11.XSync(d, 0)
            return r == 1   # AlreadyGrabbed

        if shell_has_keyboard():
            return "đang có hộp thoại khác mở"
        key(ALT_L, True)
        tap(F2)
        key(ALT_L, False)
        # probe rarely: our probe briefly grabs the keyboard and could stop the dialog's own grab
        for _ in range(4):
            time.sleep(0.6)
            if shell_has_keyboard():
                break
        else:
            return "không mở được hộp thoại Alt+F2"
        time.sleep(0.3)
        tap(KEY_R)
        time.sleep(0.15)
        tap(RETURN)
        return None
    finally:
        x11.XCloseDisplay(d)


MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def rgba(s):
    s = s.lstrip("#")
    a = 1.0
    if len(s) == 8:
        a = int(s[0:2], 16) / 255
        s = s[2:]
    return (int(s[0:2], 16) / 255, int(s[2:4], 16) / 255, int(s[4:6], 16) / 255, a)


C_BG, C_BORDER = rgba("#F0262624"), rgba("#30FFFFFF")
C_TITLE, C_DIM, C_FAINT = rgba("#A6FFFFFF"), rgba("#80FFFFFF"), rgba("#66FFFFFF")
C_WHITE, C_TEXT, C_TRACK = rgba("#FFFFFFFF"), rgba("#CCFFFFFF"), rgba("#33FFFFFF")
C_SEP, C_HOVER, C_HOVER_X = rgba("#20FFFFFF"), rgba("#30FFFFFF"), rgba("#40E5484D")
C_BLUE, C_YELLOW, C_RED = rgba("#FF4A8FE7"), rgba("#FFF2B84B"), rgba("#FFE5484D")
C_RESET = rgba("#FF6FD3B4")


def pct_color(p):
    return C_RED if p >= 90 else C_YELLOW if p >= 75 else C_BLUE


def parse_iso(s):
    if not s:
        return None
    try:
        s = re.sub(r"\.\d+", "", s.strip()).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone()
    except Exception:
        return None


def iso_utc(ts=None):
    d = datetime.now(timezone.utc) if ts is None else datetime.fromtimestamp(ts, timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_tokens(n):
    if n >= 1e9:
        return f"{n / 1e9:.2f}".rstrip("0").rstrip(".") + "B"
    if n >= 1e6:
        return f"{n / 1e6:.2f}".rstrip("0").rstrip(".") + "M"
    if n >= 1e3:
        return f"{n / 1e3:.1f}".rstrip("0").rstrip(".") + "K"
    return str(n)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def write_json(path, data):
    """Settings / cache files of the widget itself."""
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def write_login_file(path, data):
    """Rewrites a CLI login file atomically, keeping it private (0600) and every other field."""
    path = Path(path)
    tmp = Path(str(path) + ".widget-tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(str(tmp), str(path))


def file_stamp(path):
    try:
        return Path(path).stat().st_mtime
    except OSError:
        return 0


# ======================================================================================
# Accounts
# ======================================================================================
class Account:
    def __init__(self, id, provider, name=None, dir=None):
        self.id, self.provider, self.name, self.dir = id, provider, name, dir
        self.data = None
        self.error = None
        self.need_login = self.login_launched = self.fetching = False
        self.stamp_at_fail = -1
        self.profile_stamp = -1

    @property
    def is_codex(self):
        return self.provider == "codex"

    @property
    def provider_name(self):
        return "ChatGPT" if self.is_codex else "Claude"

    @property
    def display(self):
        return self.name or self.provider_name

    @property
    def email(self):
        return (self.data or {}).get("email")

    @property
    def color(self):
        return "#FF10A37F" if self.is_codex else "#FFD97757"

    @property
    def config_dir(self):
        if self.dir:
            return Path(self.dir)
        env = None if TEST_HOME else os.environ.get("CODEX_HOME" if self.is_codex else "CLAUDE_CONFIG_DIR")
        return Path(env) if env else HOME / (".codex" if self.is_codex else ".claude")

    @property
    def cred_path(self):
        return self.config_dir / ("auth.json" if self.is_codex else ".credentials.json")

    def to_json(self):
        return {"Id": self.id, "Provider": self.provider, "Name": self.name, "Dir": self.dir}


def new_id(provider):
    return f"{provider}-{uuid.uuid4().hex[:8]}"


def has_login(acc):
    doc = read_json(acc.cred_path) or {}
    if acc.is_codex:
        return bool((doc.get("tokens") or {}).get("access_token"))
    return bool((doc.get("claudeAiOauth") or {}).get("accessToken"))


# ======================================================================================
# Network
# ======================================================================================
_refresh_lock = threading.Lock()


def http(method, url, bearer=None, headers=None, body=None):
    """Returns (status, text). status 0 = network error (text holds the message)."""
    h = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if bearer:
        h["Authorization"] = f"Bearer {bearer}"
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception:
            return e.code, ""
    except Exception as e:
        return 0, str(getattr(e, "reason", e))


def is_widget_account_dir(d):
    """Folders the widget made for extra accounts; only these are ever deleted whole."""
    if not d:
        return False
    try:
        full = Path(d).resolve()
        for root in (".claude-accounts", ".codex-accounts"):
            r = (HOME / root).resolve()
            if full != r and r in full.parents:
                return True
    except Exception:
        pass
    return False


def delete_login(acc):
    """Logs the account out on this machine: deletes its login file (or the widget-made account folder).
    Returns None on success, else the error."""
    try:
        with _refresh_lock:   # no token refresh can write the file back meanwhile
            if is_widget_account_dir(acc.dir):
                if Path(acc.dir).exists():
                    shutil.rmtree(acc.dir)
            elif acc.cred_path.exists():
                acc.cred_path.unlink()
        return None
    except Exception as e:
        return str(e)


def http_error(code, text):
    """(error, need_login) for a failed usage call."""
    if code == 401:
        return "phiên đăng nhập không hợp lệ (401)", True
    if code == 403:
        return "bị từ chối (403)", False
    if code == 429:
        return "gọi quá nhiều lần (429), thử lại sau", False
    if code == 0:
        return text, False
    return f"HTTP {code}", False


_last_refresh = {}   # login file -> time the widget last refreshed it


def recently_refreshed(path):
    """True if the widget refreshed this login within 10 minutes (then a 401 means: log in again)."""
    return time.time() - _last_refresh.get(str(path), 0) < 600


def refresh_failed(code, text):
    if code in (400, 401):
        return "phiên đăng nhập đã hết hạn", True
    return "không làm mới được token (" + (text if code == 0 else f"HTTP {code}") + ")", False


# ---------------- Claude ----------------
def read_claude(path):
    o = (read_json(path) or {}).get("claudeAiOauth") or {}
    return o.get("accessToken"), float(o.get("expiresAt") or 0)


def refresh_claude(path, used_access):
    """Returns (ok, error, need_login)."""
    with _refresh_lock:
        doc = read_json(path)
        o = (doc or {}).get("claudeAiOauth")
        if not o:
            return False, "chưa đăng nhập", True
        if o.get("accessToken") != used_access and float(o.get("expiresAt") or 0) > time.time() * 1000 + 60000:
            return True, None, False   # refreshed meanwhile (e.g. by Claude Code)
        rt = o.get("refreshToken")
        if not rt:
            return False, "phiên đăng nhập đã hết hạn", True
        code, text = http("POST", "https://platform.claude.com/v1/oauth/token",
                          body={"grant_type": "refresh_token", "refresh_token": rt, "client_id": CLAUDE_CLIENT_ID})
        if code != 200:
            # Claude Code may have refreshed at the same moment (our refresh token is then already used)
            if ((read_json(path) or {}).get("claudeAiOauth") or {}).get("accessToken") not in (None, used_access):
                return True, None, False
            err, login = refresh_failed(code, text)
            return False, err, login
        r = json.loads(text)
        if not r.get("access_token"):
            return False, "không làm mới được token", False
        o["accessToken"] = r["access_token"]
        if r.get("refresh_token"):
            o["refreshToken"] = r["refresh_token"]
        o["expiresAt"] = int(time.time() * 1000 + float(r.get("expires_in") or 3600) * 1000)
        write_login_file(path, doc)
        _last_refresh[str(path)] = time.time()
        return True, None, False


def parse_claude(j):
    wins = []
    for lim in j.get("limits") or []:
        scope = lim.get("scope") or {}
        scope_name = ((scope.get("model") or {}).get("display_name")) or scope.get("surface")
        kind = lim.get("kind") or ""
        if kind == "weekly_all":
            label = "Weekly · all models"
        elif kind == "weekly_scoped":
            label = f"Weekly · {scope_name}" if scope_name else "Weekly · scoped"
        elif "session" in kind or "five_hour" in kind:
            label = "Current session"
        else:
            label = kind.replace("_", " ") + (f" · {scope_name}" if scope_name else "")
        order = 0 if lim.get("group") != "weekly" else 1 if kind == "weekly_all" else 2
        wins.append((order, {"label": label, "percentUsed": float(lim.get("percent") or 0), "resetsAt": lim.get("resets_at")}))
    if not wins:  # fallback: older response shape
        for k, v in j.items():
            if not isinstance(v, dict) or v.get("utilization") is None:
                continue
            if k == "five_hour":
                label, order = "Current session", 0
            elif k == "seven_day":
                label, order = "Weekly · all models", 1
            elif k.startswith("seven_day_"):
                label, order = "Weekly · " + k[10:].replace("_", " ").title(), 2
            else:
                label, order = k, 3
            wins.append((order, {"label": label, "percentUsed": round(float(v["utilization"])), "resetsAt": v.get("resets_at")}))
    wins.sort(key=lambda w: w[0])
    # The login file only has an internal tier code (e.g. "max") that does not always match
    # the plan name shown in Claude, so no plan name is shown for Claude.
    return {"plan": None, "email": None, "fetchedAt": iso_utc(), "windows": [w[1] for w in wins]}


def fetch_claude(path, want_profile):
    """Returns (data, error, need_login). Runs in a worker thread."""
    access, exp = read_claude(path)
    if not access:
        return None, "chưa đăng nhập", True
    refreshed = False
    # Only refresh once the token has really expired, so an active Claude Code session refreshes it itself.
    if exp and exp < time.time() * 1000 - 120000:
        ok, err, login = refresh_claude(path, access)
        if not ok:
            return None, err, login
        access, exp = read_claude(path)
        refreshed = True
    hdr = {"anthropic-beta": "oauth-2025-04-20"}
    code, text = http("GET", "https://api.anthropic.com/api/oauth/usage", access, hdr)
    if code == 401 and not refreshed and recently_refreshed(path) is False:
        ok, err, login = refresh_claude(path, access)
        if not ok:
            return None, err, login
        access, exp = read_claude(path)
        code, text = http("GET", "https://api.anthropic.com/api/oauth/usage", access, hdr)
    if code != 200:
        err, login = http_error(code, text)
        return None, err, login
    data = parse_claude(json.loads(text))
    if not data["windows"]:
        return None, "phản hồi không có dữ liệu limit", False
    if want_profile:
        pc, pt = http("GET", "https://api.anthropic.com/api/oauth/profile", access, hdr)
        if pc == 200:
            try:
                data["email"] = (json.loads(pt).get("account") or {}).get("email")
            except Exception:
                pass
    return data, None, False


# ---------------- ChatGPT (Codex) ----------------
def jwt_payload(token):
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p.encode()).decode("utf-8"))
    except Exception:
        return {}


def read_codex(path):
    t = (read_json(path) or {}).get("tokens") or {}
    return t.get("access_token"), t.get("account_id"), t.get("id_token")


def refresh_codex(path, used_access):
    with _refresh_lock:
        doc = read_json(path)
        t = (doc or {}).get("tokens")
        if not t:
            return False, "chưa đăng nhập", True
        cur = t.get("access_token")
        if cur != used_access and float(jwt_payload(cur or "").get("exp") or 0) > time.time() + 60:
            return True, None, False   # refreshed meanwhile (e.g. by Codex)
        rt = t.get("refresh_token")
        if not rt:
            return False, "phiên đăng nhập đã hết hạn", True
        code, text = http("POST", "https://auth.openai.com/oauth/token",
                          body={"client_id": CODEX_CLIENT_ID, "grant_type": "refresh_token",
                                "refresh_token": rt, "scope": "openid profile email"})
        if code != 200:
            # Codex may have refreshed at the same moment (our refresh token is then already used)
            if ((read_json(path) or {}).get("tokens") or {}).get("access_token") not in (None, used_access):
                return True, None, False
            err, login = refresh_failed(code, text)
            return False, err, login
        r = json.loads(text)
        if not r.get("access_token"):
            return False, "không làm mới được token", False
        t["access_token"] = r["access_token"]
        for k in ("id_token", "refresh_token"):
            if r.get(k):
                t[k] = r[k]
        doc["last_refresh"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        write_login_file(path, doc)
        _last_refresh[str(path)] = time.time()
        return True, None, False


CODEX_USAGE_PAGE = "https://chatgpt.com/codex/settings/usage"


def codex_usage(access, account_id, id_token, what="usage"):
    if not account_id:
        account_id = (jwt_payload(id_token or "").get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
    hdr = {"ChatGPT-Account-Id": account_id} if account_id else {}
    return http("GET", f"https://chatgpt.com/backend-api/wham/{what}", access, hdr)


_codex_resets = {}   # login file -> (asked at, count, expiry list)


def parse_reset_ends(j):
    ends = []
    for c in (j.get("credits") or []) if isinstance(j, dict) else []:
        if not isinstance(c, dict) or c.get("status", "available") not in (None, "available"):
            continue
        raw = c.get("expires_at")
        if isinstance(raw, (int, float)) and raw > 0:
            ends.append(iso_utc(raw))
        elif isinstance(raw, str):
            t = parse_iso(raw)
            if t:
                ends.append(iso_utc(t.timestamp()))
    return sorted(ends)


def codex_reset_ends(path, count, access, account_id, id_token):
    """Expiry of each unused limit reset (read only, never spends one). Asked at most every 30 minutes
    while the count stays the same; if ChatGPT refuses, the last answer is kept, else only the count shows."""
    at, old_count, old = _codex_resets.get(str(path), (0, None, []))
    if old_count == count and time.time() - at < 1800:
        return old
    ends = old if old_count == count else []
    try:
        code, text = codex_usage(access, account_id, id_token, "rate-limit-reset-credits")
        if code == 200:
            ends = parse_reset_ends(json.loads(text))
    except Exception:
        pass
    _codex_resets[str(path)] = (time.time(), count, ends)
    return ends


def reset_info(data, now):
    """("↻ 2 lượt reset · hết hạn 17/01 14:59, …", expires soon). Text is "" when there is none."""
    count = int((data or {}).get("resets") or 0)
    if count <= 0:
        return "", False
    ends, gone = [], 0
    for s in data.get("resetEnds") or []:
        t = parse_iso(s)
        if not t:
            continue
        if t <= now:
            gone += 1
        else:
            ends.append(t.astimezone())
    count -= gone
    if count <= 0:
        return "", False
    text, soon = f"↻ {count} lượt reset", False
    if ends:
        soon = (ends[0] - now).total_seconds() < 3 * 86400
        text += " · hết hạn " + ", ".join(t.strftime("%d/%m %H:%M") for t in ends[:3])
        if len(ends) > 3:
            text += ", …"
    return text, soon


def _codex_win(out, w, name):
    if not isinstance(w, dict) or w.get("used_percent") is None:
        return
    secs = float(w.get("limit_window_seconds") or 0) or float(w.get("window_minutes") or 0) * 60
    weekly = secs >= 172800
    span = "Weekly" if weekly else (f"{secs / 3600:.1f}".rstrip("0").rstrip(".") + "h" if secs > 0 else "")
    if name is None:
        label = "Weekly limit" if weekly else f"{span} limit".strip()
    elif re.search(r"week|hour|\d+h", name, re.I):
        label = name
    else:
        label = f"{name} · {'weekly' if weekly else span}"
    reset = float(w.get("reset_at") or w.get("resets_at") or 0)
    if reset <= 0 and w.get("reset_after_seconds") is not None:
        reset = time.time() + float(w["reset_after_seconds"])
    order = (0 if name is None else 2) + (1 if weekly else 0)
    out.append((order, {"label": label, "percentUsed": float(w["used_percent"]),
                        "resetsAt": iso_utc(reset) if reset > 0 else None}))


def parse_codex(j):
    out = []
    rl = j.get("rate_limit") or j.get("rate_limits") or {}
    _codex_win(out, rl.get("primary_window") or rl.get("primary"), None)
    _codex_win(out, rl.get("secondary_window") or rl.get("secondary"), None)
    for e in j.get("additional_rate_limits") or []:
        if not isinstance(e, dict):
            continue
        name = e.get("limit_name") or e.get("title") or e.get("id") or "Extra"
        src = e.get("rate_limit") or e
        _codex_win(out, src.get("primary_window"), name)
        _codex_win(out, src.get("secondary_window"), name)
    out.sort(key=lambda x: x[0])
    plan = j.get("plan_type")
    return {"plan": plan.replace("_", " ").title() if plan else None, "email": None,
            "fetchedAt": iso_utc(), "windows": [x[1] for x in out]}


def fetch_codex(path):
    access, account_id, id_token = read_codex(path)
    if not access:
        return None, "chưa đăng nhập", True
    refreshed = False
    exp = float(jwt_payload(access).get("exp") or 0)
    if exp and exp < time.time() + 60:
        ok, err, login = refresh_codex(path, access)
        if not ok:
            return None, err, login
        access, account_id, id_token = read_codex(path)
        refreshed = True
    code, text = codex_usage(access, account_id, id_token)
    if code == 401 and not refreshed and recently_refreshed(path) is False:
        ok, err, login = refresh_codex(path, access)
        if not ok:
            return None, err, login
        access, account_id, id_token = read_codex(path)
        code, text = codex_usage(access, account_id, id_token)
    if code != 200:
        err, login = http_error(code, text)
        return None, err, login
    data = parse_codex(json.loads(text))
    if not data["windows"]:
        return None, "tài khoản không có limit Codex (gói Free?)", False
    data["email"] = jwt_payload(id_token or "").get("email") or \
        (jwt_payload(access).get("https://api.openai.com/profile") or {}).get("email")
    credits = json.loads(text).get("rate_limit_reset_credits") or {}
    data["resets"] = int(credits.get("available_count") or 0)
    data["resetEnds"] = codex_reset_ends(path, data["resets"], access, account_id, id_token) \
        if data["resets"] > 0 else []
    return data, None, False


def fetch_account(acc, want_profile):
    try:
        if acc.is_codex:
            return fetch_codex(acc.cred_path)
        return fetch_claude(acc.cred_path, want_profile)
    except Exception as e:
        return None, str(e), False


# ======================================================================================
# Login terminals
# ======================================================================================
# Shared by both login scripts: install a CLI so that it works on as many machines as possible.
INSTALL_HELPERS = r'''
export PATH="$HOME/.local/bin:$PATH"

# Ubuntu may have curl only as a Snap. Its sandbox cannot write to hidden folders (~/.claude,
# ~/.local, ...), so installers that use curl inside fail with "curl: (23) ... ERROR on write".
# Make `curl` mean a normal curl for the installer, else hide the Snap one so wget is used.
use_native_downloader() {
  local c; c="$(command -v curl 2>/dev/null)"
  case "$(readlink -f "$c" 2>/dev/null)$c" in *snap*) ;; *) [ -n "$c" ] && return 0;; esac
  if [ -x /usr/bin/curl ] && ! readlink -f /usr/bin/curl | grep -q snap; then
    mkdir -p "$HOME/.cache/claude-usage-widget/bin"
    ln -sf /usr/bin/curl "$HOME/.cache/claude-usage-widget/bin/curl"
    export PATH="$HOME/.cache/claude-usage-widget/bin:$PATH"
  elif command -v wget >/dev/null 2>&1; then
    PATH="$(printf '%s' "$PATH" | tr ':' '\n' | grep -v '^/snap/' | paste -sd: -)"
    export PATH
  else
    echo
    echo "Máy chưa có công cụ tải file dùng được. Đang cài curl - nhập mật khẩu máy nếu được hỏi:"
    if command -v apt-get >/dev/null 2>&1; then sudo apt-get install -y curl
    elif command -v dnf >/dev/null 2>&1; then sudo dnf install -y curl
    elif command -v zypper >/dev/null 2>&1; then sudo zypper --non-interactive install curl
    elif command -v pacman >/dev/null 2>&1; then sudo pacman -S --needed --noconfirm curl
    fi
  fi
  hash -r 2>/dev/null
}

# download URL FILE, with retries; curl or wget, whichever works
download() {
  local i
  for i in 1 2 3; do
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL --retry 2 --connect-timeout 20 "$1" -o "$2" && [ -s "$2" ] && return 0
    fi
    if command -v wget >/dev/null 2>&1; then
      wget -q -T 20 -O "$2" "$1" && [ -s "$2" ] && return 0
    fi
    sleep 2
  done
  return 1
}

# install_cli NAME INSTALL_URL SHELL NPM_PACKAGE: the official installer, then npm as a fallback
install_cli() {
  echo
  echo "Máy chưa có $1. Đang cài từ $2 ..."
  use_native_downloader
  local tmp; tmp="$(mktemp "${TMPDIR:-/tmp}/cuw-install.XXXXXX")"
  if download "$2" "$tmp"; then
    "$3" "$tmp" && { rm -f "$tmp"; hash -r 2>/dev/null; return 0; }
  else
    echo "Không tải được bộ cài (kiểm tra kết nối mạng / proxy)."
  fi
  rm -f "$tmp"
  if command -v npm >/dev/null 2>&1; then
    echo "Thử cài bằng npm ..."
    npm install -g --prefix "$HOME/.local" "$4" && { hash -r 2>/dev/null; return 0; }
  fi
  return 1
}
'''

CLAUDE_LOGIN_SCRIPT = r'''#!/usr/bin/env bash
CFG_DIR="$1"
echo "== Đăng nhập tài khoản Claude cho Claude Usage Widget =="
#@INSTALL_HELPERS@
find_claude() {
  hash -r 2>/dev/null
  for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude" "$(command -v claude 2>/dev/null)"; do
    if [ -n "$c" ] && [ -x "$c" ]; then echo "$c"; return; fi
  done
}
CLAUDE="$(find_claude)"
if [ -z "$CLAUDE" ]; then
  install_cli "Claude Code CLI" https://claude.ai/install.sh bash @anthropic-ai/claude-code
  CLAUDE="$(find_claude)"
  if [ -z "$CLAUDE" ]; then
    echo
    echo "Cài Claude Code không thành công. Hãy thử lại hoặc cài thủ công: https://claude.ai/code"
    exec bash
  fi
fi
if [ -n "$CFG_DIR" ]; then
  mkdir -p "$CFG_DIR"
  export CLAUDE_CONFIG_DIR="$CFG_DIR"
  echo
  echo "Tài khoản này lưu đăng nhập riêng trong: $CFG_DIR"
fi
echo
echo "Trình duyệt sẽ mở trang đăng nhập Claude:"
echo "  1. Kiểm tra trình duyệt đang đăng nhập ĐÚNG tài khoản Claude muốn theo dõi"
echo "     (nếu không, đăng xuất / chuyển tài khoản trên claude.ai rồi mở lại link)"
echo "  2. Bấm Authorize"
echo "  3. Khi widget hiện limit là xong - có thể đóng cửa sổ này"
echo
if "$CLAUDE" auth login --claudeai; then
  echo; echo "Đăng nhập xong. Có thể đóng cửa sổ này."
else
  echo; echo "Đăng nhập chưa thành công. Bấm lại nút đăng nhập trên widget để thử lại."
fi
exec bash
'''

CODEX_LOGIN_SCRIPT = r'''#!/usr/bin/env bash
CFG_DIR="$1"
echo "== Đăng nhập tài khoản ChatGPT (Codex CLI) cho Claude Usage Widget =="
#@INSTALL_HELPERS@
find_codex() {
  hash -r 2>/dev/null
  for c in "$HOME/.local/bin/codex" "$HOME/.codex/bin/codex" "$HOME/bin/codex" "/usr/local/bin/codex" "$(command -v codex 2>/dev/null)"; do
    if [ -n "$c" ] && [ -x "$c" ]; then echo "$c"; return; fi
  done
}
CODEX="$(find_codex)"
if [ -z "$CODEX" ]; then
  export CODEX_NON_INTERACTIVE=1
  install_cli "Codex CLI" https://chatgpt.com/codex/install.sh sh @openai/codex
  CODEX="$(find_codex)"
  if [ -z "$CODEX" ]; then
    echo
    echo "Cài Codex CLI không thành công. Hãy thử lại hoặc cài thủ công: https://developers.openai.com/codex/cli"
    exec bash
  fi
fi
if [ -n "$CFG_DIR" ]; then
  mkdir -p "$CFG_DIR"
  export CODEX_HOME="$CFG_DIR"
  echo
  echo "Tài khoản này lưu đăng nhập riêng trong: $CFG_DIR"
fi
echo
echo "Trình duyệt sẽ mở trang đăng nhập ChatGPT:"
echo "  1. Đăng nhập ĐÚNG tài khoản ChatGPT muốn theo dõi (đăng xuất tài khoản khác nếu cần)"
echo "  2. Khi widget hiện limit là xong - có thể đóng cửa sổ này"
echo
if "$CODEX" login; then
  echo; echo "Đăng nhập xong. Có thể đóng cửa sổ này."
else
  echo; echo "Đăng nhập chưa thành công. Bấm lại nút đăng nhập trên widget để thử lại."
fi
exec bash
'''

CLAUDE_LOGIN_SCRIPT = CLAUDE_LOGIN_SCRIPT.replace("#@INSTALL_HELPERS@", INSTALL_HELPERS)
CODEX_LOGIN_SCRIPT = CODEX_LOGIN_SCRIPT.replace("#@INSTALL_HELPERS@", INSTALL_HELPERS)


def open_login_terminal(acc):
    script = CODEX_LOGIN_SCRIPT if acc.is_codex else CLAUDE_LOGIN_SCRIPT
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        path = CFG_DIR / f"login-{acc.id}.sh"
        path.write_text(script, encoding="utf-8")
        path.chmod(0o700)
    except Exception:
        return False
    # "bash -i" so CLIs on a PATH set in ~/.bashrc (nvm, npm-global...) are found
    return launch_in_terminal(["bash", "-i", str(path), acc.dir or ""])


# A terminal that works as this account: CLAUDE_CONFIG_DIR / CODEX_HOME point at its login, then
# claude / codex starts. Afterwards an interactive shell stays open with the same account.
SESSION_SCRIPT = r'''#!/usr/bin/env bash
CFG_DIR="$1"; KIND="$2"; TITLE="$3"
printf '\033]0;%s\007' "$TITLE"
export PATH="$HOME/.local/bin:$PATH"
if [ "$KIND" = codex ]; then
  NAME=codex
  if [ -n "$CFG_DIR" ]; then export CODEX_HOME="$CFG_DIR"; else unset CODEX_HOME; fi
  CANDIDATES="$HOME/.local/bin/codex $HOME/.codex/bin/codex $HOME/bin/codex /usr/local/bin/codex"
else
  NAME=claude
  if [ -n "$CFG_DIR" ]; then export CLAUDE_CONFIG_DIR="$CFG_DIR"; else unset CLAUDE_CONFIG_DIR; fi
  CANDIDATES="$HOME/.local/bin/claude $HOME/.claude/local/claude"
fi
EXE=""
for c in $CANDIDATES "$(command -v $NAME 2>/dev/null)"; do
  if [ -n "$c" ] && [ -x "$c" ]; then EXE="$c"; break; fi
done
echo "== $TITLE =="
[ -n "$CFG_DIR" ] && echo "Đăng nhập của tài khoản này: $CFG_DIR"
if [ -z "$EXE" ]; then
  echo "Máy chưa có $NAME CLI. Bấm nút đăng nhập của tài khoản này trên widget để cài."
else
  echo "Cửa sổ này dùng tài khoản trên. Gõ $NAME để mở lại sau khi thoát."
  echo
  "$EXE"
fi
exec bash
'''


def open_session_terminal(acc):
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        path = CFG_DIR / "session.sh"
        path.write_text(SESSION_SCRIPT, encoding="utf-8")
        path.chmod(0o700)
    except Exception:
        return False
    title = f"{acc.provider_name} · {acc.email or acc.display} - Claude Usage Widget"
    return launch_in_terminal(["bash", "-i", str(path), acc.dir or "", "codex" if acc.is_codex else "claude", title])


def launch_in_terminal(run):
    env = {k: v for k, v in os.environ.items() if not (_GDK_SET_BY_US and k == "GDK_BACKEND")}
    for cmd in (["gnome-terminal", "--"] + run,
                ["ptyxis", "--"] + run,
                ["kgx", "--"] + run,
                ["x-terminal-emulator", "-e", " ".join(shlex.quote(x) for x in run)],
                ["konsole", "-e"] + run,
                ["xfce4-terminal", "-x"] + run,
                ["xterm", "-e"] + run):
        if shutil.which(cmd[0]):
            subprocess.Popen(cmd, start_new_session=True, env=env, cwd=str(Path.home()))
            return True
    return False


# ======================================================================================
# Local Claude Code token counts
# ======================================================================================
RX_ID = re.compile(r'"id":"(msg_[^"]+)"')
RX_TS = re.compile(r'"timestamp":"([^"]+)"')
RX_NUMS = [re.compile(r'"%s":(\d+)' % k) for k in
           ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
_file_cache = {}


def _read_file(path):
    recs = []
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                mi, mt = RX_ID.search(line), RX_TS.search(line)
                if not mi or not mt:
                    continue
                t = parse_iso(mt.group(1))
                if not t:
                    continue
                total = sum(int(m.group(1)) for m in (rx.search(line) for rx in RX_NUMS) if m)
                recs.append((mi.group(1), t, total))
    except Exception:
        pass
    return recs


def local_usage():
    now = datetime.now().astimezone()
    since = now - timedelta(days=7)
    by_id = {}
    if PROJECTS_DIR.exists():
        for p in PROJECTS_DIR.rglob("*.jsonl"):
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if mtime < since.timestamp():
                continue
            c = _file_cache.get(p)
            if not c or c[0] != mtime:
                c = (mtime, _read_file(p))
                _file_cache[p] = c
            for mid, t, total in c[1]:
                if t >= since:
                    by_id[mid] = (t, total)
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = sum(v[1] for v in by_id.values() if v[0] >= start_today)
    week = sum(v[1] for v in by_id.values())
    return today, week


def effective(win, now):
    """(percent, reset text), accounting for resets that already happened."""
    pct = float(win.get("percentUsed") or 0)
    reset = parse_iso(win.get("resetsAt"))
    if reset is None:
        return pct, ""
    r = reset + timedelta(seconds=30)   # round to nearest minute
    if now >= r:
        return 0.0, "Đã reset"
    hr = r.hour % 12 or 12
    return pct, f"Resets {MONTHS[r.month - 1]} {r.day}, {hr}:{r.minute:02d} {'AM' if r.hour < 12 else 'PM'}"


def age_text(now, fetched):
    age = (now - fetched).total_seconds()
    if age < 60:
        a = "vừa xong"
    elif age < 3600:
        a = f"{int(age // 60)} phút trước"
    elif age < 86400:
        a = f"{int(age // 3600)} giờ trước"
    else:
        a = f"{int(age // 86400)} ngày trước"
    return a, age


# ======================================================================================
# Widget
# ======================================================================================
# ======================================================================================
# Updates from GitHub Releases
# ======================================================================================
def version_tuple(v):
    """"v1.2.0" / "1.2" / "0.0.0-dev" -> (1, 2, 0) for comparing."""
    nums = re.findall(r"\d+", str(v or "").split("-", 1)[0])[:3]
    return tuple(int(n) for n in nums) + (0,) * (3 - len(nums))


def updates_enabled():
    return bool(GITHUB_REPO) or bool(UPDATE_FEED)


SHA_LINE_RX = re.compile(r"^\s*sha256\s+(\S+)\s+([0-9a-fA-F]{64})\s*$")


def fetch_latest_release():
    """The newest GitHub release as {version, notes, page, url, size, sha256}. Raises on errors.
    Only GitHub is contacted, with no token or user data."""
    if UPDATE_FEED:
        with open(UPDATE_FEED, encoding="utf-8") as f:
            rel = json.load(f)
    else:
        req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                     headers={"User-Agent": f"{UPDATE_ASSET}/{APP_VERSION}",
                                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
            rel = json.loads(r.read().decode("utf-8"))
    if not isinstance(rel, dict) or not rel.get("tag_name"):
        raise ValueError("phản hồi không hợp lệ")
    body = str(rel.get("body") or "").replace("\r", "")
    sha, notes = "", []
    for line in body.split("\n"):
        m = SHA_LINE_RX.match(line)
        if m:
            if m.group(1) == UPDATE_ASSET:
                sha = m.group(2).lower()
        else:
            notes.append(line)
    asset = next((a for a in (rel.get("assets") or []) if isinstance(a, dict) and a.get("name") == UPDATE_ASSET), {})
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"version": str(rel["tag_name"]).strip().lstrip("vV"),
            "notes": "\n".join(notes).strip(),
            "page": str(rel.get("html_url") or (f"https://github.com/{GITHUB_REPO}/releases/latest" if GITHUB_REPO else "")),
            "url": str(asset.get("browser_download_url") or ""), "size": size, "sha256": sha}


def download_update(info, progress):
    """Download the new program next to this one, check it and swap it in (runs in a thread;
    progress(percent) is called from it). Returns None, or (error text, folder not writable)."""
    url = info.get("url") or ""
    if not url:
        return "Bản phát hành này chưa có file cho Ubuntu.", False
    if not info.get("sha256"):
        return "Bản phát hành thiếu mã kiểm tra, hãy tải thủ công.", False
    if not (url.startswith("https://") or (UPDATE_FEED and url.startswith("file:"))):
        return "Địa chỉ tải không hợp lệ.", False
    folder = os.path.dirname(INSTALL_PATH)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    if not os.access(folder, os.W_OK):
        return f"Không ghi được vào thư mục {folder}. Hãy tải bản mới thủ công.", True
    tmp = INSTALL_PATH + ".new"
    h, got, last = hashlib.sha256(), 0, -1
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"{UPDATE_ASSET}/{APP_VERSION}"})
        ctx = ssl.create_default_context() if url.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r, open(tmp, "wb") as f:
            total = info.get("size") or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if got > 200 * 1024 * 1024:
                    raise ValueError("file quá lớn")
                pct = min(99, got * 100 // total) if total else -1
                if pct != last:
                    last = pct
                    progress(pct)
        if info.get("size") and got != info["size"]:
            raise ValueError("file tải về không đủ dung lượng")
        if h.hexdigest() != info["sha256"]:
            raise ValueError("mã kiểm tra không khớp")
        os.chmod(tmp, 0o755)
        os.replace(tmp, INSTALL_PATH)
    except PermissionError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return f"Không ghi được vào thư mục {folder}. Hãy tải bản mới thủ công.", True
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return f"Không cập nhật được: {e}", False
    return None


def open_url(url):
    if not url:
        return
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:
        pass

def send_notification(title, body):
    icon = str(ICON_FILE) if ICON_FILE.exists() else "dialog-information"
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(["notify-send", "-a", "Claude Usage", "-i", icon, title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return
        except Exception:
            pass
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                      "org.freedesktop.Notifications", "Notify",
                      GLib.Variant("(susssasa{sv}i)", ("Claude Usage", 0, icon, title, body, [], {}, -1)),
                      None, Gio.DBusCallFlags.NONE, 2000, None)
    except Exception:
        pass

class Widget(Gtk.Window):
    def __init__(self):
        super().__init__(title="Claude Usage")
        saved = read_json(SETTINGS_FILE, {}) or {}
        self.settings = {"x": saved.get("x"), "y": saved.get("y"),
                         "topmost": saved.get("topmost", True), "collapsed": saved.get("collapsed", False),
                         "scale": saved.get("scale", 1.0),
                         # grid of the expanded view (and the top-bar popup): 0 = automatic, else 1-4 columns
                         "columns": saved.get("columns") if type(saved.get("columns")) is int
                         and saved.get("columns") in COLUMN_CHOICES else 0,
                         # limit shown by the collapsed rings (and the top bar) for Claude accounts:
                         # "" = Weekly · all models, "max" = the highest, else a limit name
                         "ring_limit": saved.get("ring_limit") if isinstance(saved.get("ring_limit"), str) else ""}
        self.accounts = []
        if isinstance(saved.get("accounts"), list):
            for a in saved["accounts"]:
                if isinstance(a, dict) and a.get("Provider") in ("claude", "codex"):
                    self.accounts.append(Account(a.get("Id") or new_id(a["Provider"]), a["Provider"], a.get("Name"), a.get("Dir")))
        else:
            # first run / older version: the default Claude Code login, plus Codex if already logged in
            self.accounts.append(Account("claude-default", "claude"))
            codex = Account("codex-default", "codex")
            if codex.cred_path.exists():
                self.accounts.append(codex)
        for a in self.accounts:
            a.data = self.load_official(a)
        if not isinstance(saved.get("accounts"), list):
            self.save_settings()   # the top-bar extension reads the account list from this file

        self.local = (0, 0)
        self.hover = None
        self.hits = {}      # name -> (x, y, w, h)
        self.tips = []      # (rect, tooltip)
        self._save_id = None
        self._applying = False
        self.settings_win = None
        self.settings_status = {}
        self.settings_cols_combo = None
        self.scroller = None   # Gtk.ScrolledWindow around the drawing, only while it is taller than the screen

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.set_keep_above(bool(self.settings["topmost"]))
        self.stick()

        self.area = Gtk.DrawingArea()
        self.area.set_size_request(WIDTH, 200)
        self.add(self.area)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.POINTER_MOTION_MASK
                             | Gdk.EventMask.LEAVE_NOTIFY_MASK | Gdk.EventMask.SCROLL_MASK
                             | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("leave-notify-event", self.on_leave)
        self.area.set_has_tooltip(True)
        self.area.connect("query-tooltip", self.on_tooltip)
        self.connect("configure-event", self.on_configure)
        self.connect("destroy", Gtk.main_quit)

        display = self.get_screen().get_display()
        primary = (display.get_primary_monitor() or display.get_monitor(0)).get_workarea()
        x, y = self.settings.get("x"), self.settings.get("y")
        if x is None or y is None:
            x, y = primary.x + primary.width - WIDTH - 20, primary.y + 20
        else:
            # keep the saved position inside the usable area of its monitor (below the top bar,
            # on screen), so the widget can never get stuck where it cannot be clicked
            x, y = int(x), int(y)
            mon = display.get_monitor_at_point(x + 20, y + 10) or display.get_monitor(0)
            r = mon.get_workarea()
            x = max(r.x, min(x, r.x + r.width - 120))
            y = max(r.y, min(y, r.y + r.height - 40))
        self.move(x, y)

        self.build_menu()
        self.init_updates()
        self.ensure_app_menu()
        self.refresh_local()
        GLib.timeout_add_seconds(REFRESH_EVERY_SEC, self.on_tick)
        GLib.timeout_add_seconds(FETCH_EVERY_SEC, self.on_fetch_tick)
        GLib.timeout_add_seconds(3, self.on_cred_tick)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.on_show_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, self.on_reload_signal)
        self.fetch_all()

    # ----- settings / position -----
    def save_settings(self):
        d = dict(self.settings)
        d["accounts"] = [a.to_json() for a in self.accounts]
        write_json(SETTINGS_FILE, d)

    def on_configure(self, _w, ev):
        x, y = self.get_position()
        self.settings["x"], self.settings["y"] = x, y
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(600, self._delayed_save)
        return False

    def _delayed_save(self):
        self._save_id = None
        self.save_settings()
        return False

    @staticmethod
    def official_path(acc):
        return CFG_DIR / f"official-{acc.id}.json"

    def load_official(self, acc):
        path = self.official_path(acc)
        if not path.exists() and acc.id == "claude-default":
            path = LEGACY_OFFICIAL_FILE
        d = read_json(path)
        if isinstance(d, dict) and path == LEGACY_OFFICIAL_FILE:
            d["plan"] = None
        return d if isinstance(d, dict) else None

    # ----- menu -----
    def build_menu(self):
        self.menu = Gtk.Menu()
        it = Gtk.MenuItem(label="Tải lại limit ngay")
        it.connect("activate", lambda *_: self.fetch_all(manual=True))
        self.menu.append(it)
        it = Gtk.MenuItem(label="Cài đặt tài khoản…")
        it.connect("activate", lambda *_: self.open_settings())
        self.menu.append(it)
        self.mi_top = Gtk.CheckMenuItem(label="Luôn nổi trên cùng")
        self.mi_top.set_active(bool(self.settings["topmost"]))
        self.mi_top.connect("toggled", self.on_toggle_top)
        size_menu = Gtk.Menu()
        self.size_items = []
        for v in SCALES:
            item = Gtk.CheckMenuItem(label=scale_text(v))
            item.set_draw_as_radio(True)
            item.set_active(abs(v - self.scale) < 0.001)
            item.connect("toggled", self.on_size_item, v)
            size_menu.append(item)
            self.size_items.append((item, v))
        mi_size = Gtk.MenuItem(label="Kích thước hiển thị")
        mi_size.set_submenu(size_menu)
        self.menu.append(mi_size)
        cols_menu = Gtk.Menu()
        self.column_items = []
        for c in COLUMN_CHOICES:
            item = Gtk.CheckMenuItem(label=columns_text(c))
            item.set_draw_as_radio(True)
            item.set_active(c == self.settings["columns"])
            item.connect("toggled", self.on_columns_item, c)
            cols_menu.append(item)
            self.column_items.append((item, c))
        mi_cols = Gtk.MenuItem(label="Bố cục")
        mi_cols.set_submenu(cols_menu)
        self.menu.append(mi_cols)
        self.menu.append(self.mi_top)
        self.mi_auto = Gtk.CheckMenuItem(label="Tự chạy khi đăng nhập")
        self.mi_auto.set_active(AUTOSTART_ENTRY.exists())
        self.mi_auto.connect("toggled", self.on_toggle_autostart)
        self.menu.append(self.mi_auto)
        it = Gtk.MenuItem(label="Thêm vào menu ứng dụng")
        it.connect("activate", lambda *_: self.add_app_menu())
        self.menu.append(it)
        self.mi_bar = Gtk.CheckMenuItem(label="Hiện usage trên thanh trên cùng")
        self.mi_bar.set_active(top_bar_enabled())
        self.mi_bar.connect("toggled", self.on_toggle_bar)
        self.menu.append(self.mi_bar)
        self.mi_reload_bar = Gtk.MenuItem(label="Nạp lại thanh trên cùng")
        self.mi_reload_bar.set_tooltip_text("Dùng khi usage trên thanh trên cùng hiển thị chưa đúng hoặc chưa cập nhật giao diện mới.")
        self.mi_reload_bar.connect("activate", lambda *_: self.reload_top_bar())
        self.menu.append(self.mi_reload_bar)
        self.menu.connect("show", lambda *_: self.mi_reload_bar.set_visible(top_bar_enabled()))
        self.menu.append(Gtk.SeparatorMenuItem())
        self.mi_update = Gtk.MenuItem(label="Cập nhật…")
        self.mi_update.connect("activate", lambda *_: self.open_update_dialog())
        self.menu.append(self.mi_update)
        it = Gtk.MenuItem(label="Kiểm tra cập nhật")
        it.connect("activate", lambda *_: self.check_updates(manual=True))
        self.menu.append(it)
        self.menu.append(Gtk.SeparatorMenuItem())
        it = Gtk.MenuItem(label="Thoát")
        it.connect("activate", lambda *_: self.quit_widget())
        self.menu.append(it)
        it = Gtk.MenuItem(label=f"Phiên bản {APP_VERSION}")
        it.set_sensitive(False)
        self.menu.append(it)
        self.menu.connect("show", self.on_menu_show_update)
        self.menu.show_all()

    @staticmethod
    def desktop_entry():
        try:
            ICON_FILE.parent.mkdir(parents=True, exist_ok=True)
            ICON_FILE.write_text(ICON_SVG, encoding="utf-8")
        except Exception:
            pass
        return ("[Desktop Entry]\nType=Application\nName=Claude Usage Widget\n"
                "Comment=Hiển thị usage limit của Claude / ChatGPT trên desktop\n"
                f'Exec={PYTHON} "{SELF_PATH}"\nIcon={ICON_FILE}\nTerminal=false\nCategories=Utility;\n')

    def info(self, text, parent=None):
        d = Gtk.MessageDialog(transient_for=parent or self.dialog_parent(), modal=True, message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.OK, text=text)
        d.set_keep_above(True)
        d.set_position(Gtk.WindowPosition.CENTER)
        d.connect("map", lambda w: GLib.idle_add(raise_window, w))
        d.run()
        d.destroy()

    def ensure_app_menu(self):
        """GNOME Files does not run scripts on double-click, so register the widget as an app
        (Activities / app grid, can be pinned to the dock). Also fixes the entry if the file moved."""
        if TEST_HOME:
            return
        try:
            os.chmod(SELF_PATH, os.stat(SELF_PATH).st_mode | 0o111)
        except Exception:
            pass
        try:
            entry = self.desktop_entry()
            if not APPS_ENTRY.exists() or APPS_ENTRY.read_text(encoding="utf-8") != entry:
                APPS_ENTRY.parent.mkdir(parents=True, exist_ok=True)
                APPS_ENTRY.write_text(entry, encoding="utf-8")
            if AUTOSTART_ENTRY.exists() and AUTOSTART_ENTRY.read_text(encoding="utf-8") != entry:
                AUTOSTART_ENTRY.write_text(entry, encoding="utf-8")
        except Exception:
            pass
        # for the top-bar extension: where to start the widget from, and keep its files current
        try:
            (CFG_DIR / "launcher").write_text(SELF_PATH + "\n", encoding="utf-8")
            if EXT_DIR.exists():
                write_extension_files()
        except Exception:
            pass

    def quit_widget(self):
        if top_bar_enabled():
            # tell the top-bar extension not to start the widget again until the user opens it
            try:
                (CFG_DIR / "stopped").write_text("1", encoding="utf-8")
            except Exception:
                pass
        self.destroy()

    def on_toggle_bar(self, item):
        on = item.get_active()
        try:
            err = set_top_bar(on)
        except Exception as e:
            err = str(e)
        if err:
            item.handler_block_by_func(self.on_toggle_bar)
            item.set_active(not on)
            item.handler_unblock_by_func(self.on_toggle_bar)
            self.info("Không bật được: " + err if on else "Không tắt được: " + err)
            return
        if on:
            # give GNOME a moment to act on the setting before asking whether it loaded the code
            GLib.timeout_add(1000, self.check_top_bar, True)

    @staticmethod
    def is_x11():
        return os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11"

    def check_top_bar(self, just_enabled=False):
        """GNOME has not loaded the current top-bar code yet (first install, or the widget was updated)."""
        if self._applying or not top_bar_needs_reload():
            return False
        if not self.is_x11():
            if not X11_SWITCH_STAMP.exists() and xorg_session_name():
                return False   # maybe_switch_to_x11 moves this user to X11 and offers to log out
            self.info("Để usage hiện trên thanh trên cùng: đăng xuất rồi đăng nhập lại 1 lần "
                      "(máy đang dùng phiên Wayland nên không tự áp dụng được).")
            return False
        head = ("Bấm OK để hiện usage lên thanh trên cùng." if just_enabled
                else "Tiện ích usage trên thanh trên cùng vừa được cập nhật. Bấm OK để áp dụng.")
        self.info(head + "\nThanh trên cùng sẽ nháy khoảng 1 giây, các cửa sổ vẫn giữ nguyên.\n\n"
                  "Khi đã hiện trên thanh: bấm ✕ chỉ ẩn widget, số liệu vẫn được cập nhật. "
                  "Mở lại widget: bấm vào usage trên thanh → Mở widget. Tắt hẳn: chuột phải → Thoát.")
        GLib.timeout_add(400, self.apply_top_bar)
        self._applying = True
        return False

    def reload_top_bar(self):
        if self._applying:
            return
        if not self.is_x11():
            self.info("Máy đang dùng phiên Wayland: đăng xuất rồi đăng nhập lại để nạp lại thanh trên cùng.")
            return
        try:
            write_extension_files()
        except Exception:
            pass
        self.info("Bấm OK để nạp lại thanh trên cùng (thanh nháy khoảng 1 giây, các cửa sổ vẫn giữ nguyên).")
        self._applying = True
        GLib.timeout_add(400, self.apply_top_bar)

    def apply_top_bar(self):
        self._applying = True

        def work():
            # one GNOME restart reloads every extension: if the other widget (Claude Usage /
            # Server Monitor) just restarted it, don't press Alt+F2 again, only wait for it
            try:
                recent = time.time() - SHELL_RESTART_STAMP.stat().st_mtime < 45
            except OSError:
                recent = False
            if recent:
                err = None
            else:
                try:
                    SHELL_RESTART_STAMP.parent.mkdir(parents=True, exist_ok=True)
                    SHELL_RESTART_STAMP.write_text(str(os.getpid()), encoding="utf-8")
                except OSError:
                    pass
                try:
                    err = restart_gnome_shell()
                except Exception as e:
                    err = str(e)
            GLib.idle_add(self.on_top_bar_applied, err)
        threading.Thread(target=work, daemon=True).start()
        return False

    def on_top_bar_applied(self, err):
        if err:
            self._applying = False
            self.info(f"Chưa tự áp dụng được ({err}).\n"
                      "Đăng xuất rồi đăng nhập lại 1 lần là usage sẽ hiện trên thanh trên cùng.")
            return False

        # GNOME takes a few seconds to come back (longer on a slow machine / VM): poll up to 40 s
        tries = {"n": 0}

        def verify():
            tries["n"] += 1
            if not top_bar_needs_reload() and top_bar_running():
                self._applying = False
                return False
            if tries["n"] < 20:
                return True
            self._applying = False
            err = top_bar_error()
            if err:
                self.info("Tiện ích trên thanh trên cùng bị lỗi khi nạp:\n" + err[:400] +
                          "\n\nHãy chụp màn hình thông báo này gửi người phát triển.")
            else:
                self.info("Thanh trên cùng chưa nạp được tiện ích.\n"
                          "Chuột phải widget → \"Nạp lại thanh trên cùng\", hoặc đăng xuất rồi đăng nhập lại 1 lần.")
            return False
        GLib.timeout_add_seconds(2, verify)
        return False

    def add_app_menu(self):
        try:
            APPS_ENTRY.parent.mkdir(parents=True, exist_ok=True)
            APPS_ENTRY.write_text(self.desktop_entry(), encoding="utf-8")
            self.info("Đã thêm \"Claude Usage Widget\" vào menu ứng dụng.\n"
                      "Widget đã tự cài vào ~/.local/share/claude-usage-widget, file vừa tải về có thể xoá.")
        except Exception as e:
            self.info(f"Không thêm được: {e}")

    def on_toggle_autostart(self, item):
        try:
            if item.get_active():
                AUTOSTART_ENTRY.parent.mkdir(parents=True, exist_ok=True)
                AUTOSTART_ENTRY.write_text(self.desktop_entry(), encoding="utf-8")
            elif AUTOSTART_ENTRY.exists():
                AUTOSTART_ENTRY.unlink()
        except Exception as e:
            self.info(f"Không đổi được: {e}")

    def on_toggle_top(self, item):
        self.settings["topmost"] = item.get_active()
        self.set_keep_above(self.settings["topmost"])
        self.save_settings()

    # ----- updates (GitHub Releases) -----
    def init_updates(self):
        self.update_info = None       # newer release found, or None
        self.update_notified = None   # version already announced in this run
        self.update_dialog = None
        self.update_busy = False
        st = read_json(UPDATE_STATE_FILE, {}) or {}
        self.update_snooze = st if isinstance(st, dict) else {}
        self.write_update_status()
        if updates_enabled():
            GLib.timeout_add_seconds(30, self.on_update_tick, True)

    def on_update_tick(self, first=False):
        self.check_updates()
        if first:
            GLib.timeout_add_seconds(UPDATE_EVERY_SEC, self.on_update_tick)
            return False
        return True

    def update_snoozed(self):
        info = getattr(self, "update_info", None)
        if not info:
            return False
        st = getattr(self, "update_snooze", {}) or {}
        try:
            until = float(st.get("snoozeUntil") or 0)
        except (TypeError, ValueError):
            until = 0
        return st.get("snoozeVersion") == info["version"] and until > time.time()

    def update_available(self):
        """The new version shown on the banner and the top bar (None if none, or "Để sau")."""
        info = getattr(self, "update_info", None)
        return info["version"] if info and not self.update_snoozed() else None

    def on_menu_show_update(self, *_):
        info = getattr(self, "update_info", None)
        self.mi_update.set_visible(bool(info))
        if info:
            self.mi_update.get_child().set_markup(
                f"<b>Cập nhật lên {GLib.markup_escape_text(info['version'])}…</b>")

    def check_updates(self, manual=False):
        if not updates_enabled():
            if manual:
                self.info("Bản này chưa gắn với GitHub nên không kiểm tra cập nhật được.")
            return

        def work():
            try:
                res, err = fetch_latest_release(), None
            except Exception as e:
                res, err = None, str(e) or e.__class__.__name__
            GLib.idle_add(self.on_update_checked, res, err, manual)
        threading.Thread(target=work, daemon=True).start()

    def on_update_checked(self, res, err, manual):
        if err or not res:
            if manual:
                self.info(f"Không kiểm tra được bản mới: {err or 'không có dữ liệu'}")
            return False
        newer = version_tuple(res["version"]) > version_tuple(APP_VERSION)
        if not self.update_busy:
            self.update_info = res if newer else None
        self.write_update_status()
        self.area.queue_draw()
        if not newer:
            if manual:
                self.info(f"Đang dùng bản mới nhất ({APP_VERSION}).")
            return False
        if manual:
            self.open_update_dialog()
        elif not self.update_snoozed() and self.update_notified != res["version"]:
            self.update_notified = res["version"]
            send_notification(f"{APP_TITLE}: có bản mới {res['version']}", "Bấm Cập nhật trên widget để cài.")
        return False

    def open_update_dialog(self):
        if not getattr(self, "update_info", None):
            self.check_updates(manual=True)   # opens this dialog again once a newer version is found
            return False
        if self.update_dialog:
            raise_window(self.update_dialog)
            return False
        info = self.update_info
        d = Gtk.Dialog(title=f"Cập nhật {APP_TITLE}", transient_for=self.dialog_parent(), modal=False)
        d.set_default_size(440, -1)
        d.set_keep_above(True)
        box = d.get_content_area()
        box.set_spacing(10)
        box.set_border_width(14)
        head = Gtk.Label(xalign=0)
        head.set_line_wrap(True)
        head.set_markup(f"<b>Cập nhật {GLib.markup_escape_text(APP_TITLE)} từ {GLib.markup_escape_text(APP_VERSION)} "
                        f"lên {GLib.markup_escape_text(info['version'])}?</b>")
        box.pack_start(head, False, False, 0)
        if info["notes"]:
            tv = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            tv.get_buffer().set_text(info["notes"][:6000])
            sc = Gtk.ScrolledWindow()
            smooth_wheel(sc)
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_shadow_type(Gtk.ShadowType.IN)
            sc.set_min_content_height(60)
            sc.set_max_content_height(220)   # about 12 lines, then it scrolls
            sc.set_propagate_natural_height(True)
            sc.add(tv)
            box.pack_start(sc, True, True, 0)
        status = Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        box.pack_start(status, False, False, 0)
        page_btn = d.add_button("Mở trang tải", 1)
        d.add_button("Để sau", Gtk.ResponseType.CANCEL)
        ok = d.add_button("Cập nhật", Gtk.ResponseType.OK)
        ok.get_style_context().add_class("suggested-action")
        d.set_default_response(Gtk.ResponseType.OK)
        d.connect("response", self.on_update_response)
        d.connect("destroy", self.on_update_dialog_destroy)
        d.show_all()
        page_btn.hide()
        GLib.idle_add(raise_window, d)
        self.update_dialog, self.update_status, self.update_page_btn = d, status, page_btn
        return False

    def on_update_dialog_destroy(self, d):
        if self.update_dialog is d:
            self.update_dialog = None

    def on_update_response(self, d, resp):
        if resp == 1:
            open_url((self.update_info or {}).get("page"))
            return
        if resp == Gtk.ResponseType.OK:
            if self.update_busy or not self.update_info:
                return
            self.update_busy = True
            d.set_response_sensitive(Gtk.ResponseType.OK, False)
            d.set_response_sensitive(Gtk.ResponseType.CANCEL, False)
            self.update_status.set_text("Đang tải…")
            info = dict(self.update_info)

            def work():
                err = download_update(info, lambda p: GLib.idle_add(self.on_update_progress, p))
                GLib.idle_add(self.on_update_downloaded, err, info["version"])
            threading.Thread(target=work, daemon=True).start()
            return
        if self.update_busy:
            return   # downloading: the dialog stays until it is done
        if resp == Gtk.ResponseType.CANCEL and self.update_info:
            # "Để sau": no banner, top-bar item or notification for this version for 24 hours
            self.update_snooze = {"snoozeVersion": self.update_info["version"], "snoozeUntil": int(time.time()) + 86400}
            write_json(UPDATE_STATE_FILE, self.update_snooze)
            self.write_update_status()
            self.area.queue_draw()
        d.destroy()

    def on_update_progress(self, pct):
        if self.update_dialog and self.update_busy:
            self.update_status.set_text(f"Đang tải… {pct} %" if pct >= 0 else "Đang tải…")
        return False

    def on_update_downloaded(self, err, version):
        self.update_busy = False
        if err:
            text, not_writable = err
            if self.update_dialog:
                self.update_status.set_markup(f'<span foreground="#E5484D">{GLib.markup_escape_text(text)}</span>')
                self.update_dialog.set_response_sensitive(Gtk.ResponseType.OK, not not_writable)
                self.update_dialog.set_response_sensitive(Gtk.ResponseType.CANCEL, True)
                self.update_page_btn.show()
            else:
                self.info(text)
            return False
        if self.update_dialog:
            self.update_status.set_text(f"Đã cài bản {version}, đang khởi động lại…")
        # the new program waits for this one to exit, then takes over (same window state)
        args = [PYTHON, INSTALL_PATH, "--updated", f"--wait-pid={os.getpid()}"]
        if not self.get_visible():
            args.append("--background")
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as e:
            self.info(f"Đã cài bản mới nhưng không khởi động lại được ({e}). Hãy mở lại widget.")
            return False
        GLib.timeout_add(400, self._exit_for_update)
        return False

    def _exit_for_update(self):
        self.destroy()   # not quit_widget(): the top bar must not treat this as "Thoát"
        return False

    def draw_update_banner(self, cr, y, W, pad):
        v = self.update_available()
        if not v:
            return y
        h = 24
        cr.set_source_rgba(0.29, 0.56, 0.91, 0.34 if self.hover == "update" else 0.20)
        self.rounded(cr, pad, y, W - 2 * pad, h, 7)
        cr.fill()
        self.text(cr, f"⬆ Có bản mới {v} — Cập nhật", pad + 10, y, 11.5, (1, 1, 1, 1), bold=True,
                  maxw=W - 2 * pad - 20, vcenter_h=h)
        self.hits["update"] = (pad, y, W - 2 * pad, h)
        self.tips.append(((pad, y, W - 2 * pad, h), f"Bấm để cập nhật từ {APP_VERSION} lên {v}"))
        return y + h + 10

    def draw_update_dot(self, cr, x, y):
        v = self.update_available()
        if not v:
            return
        cr.set_source_rgba(0.29, 0.56, 0.91, 1)
        cr.arc(x, y, 3.5, 0, 2 * math.pi)
        cr.fill()
        self.hits["update"] = (x - 8, y - 8, 16, 16)
        self.tips.append(((x - 8, y - 8, 16, 16), f"Có bản mới {v} — bấm để cập nhật"))
    def write_update_status(self):
        self.write_status()   # "_update" in status.json, for the top bar
    def dialog_parent(self):
        # a hidden parent (widget closed to the top bar) would keep dialogs from showing up front
        for w in (self.settings_win, self):
            if w is not None and w.get_visible():
                return w
        return None

    # ----- data -----
    def refresh_local(self):
        try:
            self.local = local_usage()
        except Exception:
            pass

    def on_tick(self):
        self.refresh_local()
        self.write_status()
        self.area.queue_draw()
        return True

    def on_fetch_tick(self):
        self.fetch_all()
        return True

    def fetch_all(self, manual=False):
        # accounts waiting for a login are retried by on_cred_tick when their login file changes,
        # so the timer does not keep refreshing a token the provider rejects
        for a in list(self.accounts):
            if manual or not a.need_login:
                self.start_fetch(a)

    def start_fetch(self, acc):
        if acc.fetching:
            return
        acc.fetching = True
        self.area.queue_draw()
        path = acc.cred_path
        want_profile = not acc.email or acc.profile_stamp != file_stamp(path)

        def work():
            data, err, login = fetch_account(acc, want_profile)
            GLib.idle_add(self.on_fetched, acc, data, err, login, file_stamp(path))

        threading.Thread(target=work, daemon=True).start()

    def on_fetched(self, acc, data, err, login, stamp_after):
        acc.fetching = False
        if acc in self.accounts:
            acc.error = err
            acc.need_login = data is None and login
            if acc.need_login:
                acc.stamp_at_fail = stamp_after
            else:
                acc.login_launched = False
            if data:
                if not data.get("email") and acc.data:
                    data["email"] = acc.data.get("email")
                elif data.get("email"):
                    acc.profile_stamp = stamp_after
                acc.data = data
                write_json(self.official_path(acc), data)
        self.write_status()
        self.refresh_local()
        self.area.queue_draw()
        self.refresh_settings_status()
        return False

    def write_status(self):
        """Per-account state for the top-bar extension (it cannot see errors otherwise)."""
        st = {a.id: {"error": a.error, "needLogin": bool(a.need_login)} for a in self.accounts}
        today, week = self.local
        st["_local"] = f"Hôm nay {fmt_tokens(today)} · 7 ngày {fmt_tokens(week)}"
        st["_update"] = self.update_available() if hasattr(self, "update_snooze") else None
        st["_version"] = APP_VERSION
        if read_json(CFG_DIR / "status.json") != st:
            write_json(CFG_DIR / "status.json", st)

    # signals from the top-bar extension
    def on_show_signal(self):
        # the top bar writes what to open into "command" before signalling
        cmd_file = CFG_DIR / "command"
        try:
            cmd = cmd_file.read_text(encoding="utf-8").strip()
            cmd_file.unlink()
        except OSError:
            cmd = ""
        before = {id(w) for w in Gtk.Window.list_toplevels() if w.get_visible()}
        # windows this opens must come up front (see raise_window)
        GLib.timeout_add(150, raise_new_windows, before)
        if cmd == "settings":
            self.open_settings()
        elif cmd == "update":
            self.open_update_dialog()
        elif cmd.startswith("term:"):
            self.open_terminal_for(cmd[5:])
        elif cmd.startswith("login:"):
            acc = next((a for a in self.accounts if a.id == cmd[6:]), None)
            if acc:
                self.start_login(acc)
        else:
            self.show_all()
            raise_window(self)
        return True

    def open_terminal_for(self, acc_id):
        acc = next((a for a in self.accounts if a.id == acc_id), None)
        if acc and not open_session_terminal(acc):
            self.info("Không tìm thấy Terminal trên máy này.")
        return False

    def on_reload_signal(self):
        self.fetch_all(manual=True)
        return True

    def on_cred_tick(self):
        # accounts waiting for a login: fetch as soon as their login file changes and holds a token
        for a in list(self.accounts):
            if a.need_login and not a.fetching and file_stamp(a.cred_path) != a.stamp_at_fail and has_login(a):
                self.start_fetch(a)
        return True

    def start_login(self, acc):
        if open_login_terminal(acc):
            acc.need_login = True
            acc.login_launched = True
            acc.stamp_at_fail = file_stamp(acc.cred_path)
        else:
            cmd = ("curl -fsSL https://chatgpt.com/codex/install.sh | sh\n  codex login" if acc.is_codex
                   else "curl -fsSL https://claude.ai/install.sh | bash\n  ~/.local/bin/claude auth login")
            self.info("Không tìm thấy Terminal. Hãy mở Terminal và chạy:\n  " + cmd, self.settings_win)
        self.area.queue_draw()
        self.refresh_settings_status()

    # ----- account management -----
    def add_account(self, provider):
        d = None
        if any(a.provider == provider and not a.dir for a in self.accounts):
            root = HOME / (".codex-accounts" if provider == "codex" else ".claude-accounts")
            n = 2
            while (root / f"account-{n}").exists():
                n += 1
            d = str(root / f"account-{n}")
            try:
                Path(d).mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
        acc = Account(new_id(provider), provider, None, d)
        self.accounts.append(acc)
        self.save_settings()
        if has_login(acc):
            self.start_fetch(acc)
        else:
            self.start_login(acc)
        self.area.queue_draw()
        self.rebuild_settings()

    def remove_account(self, acc):
        who = acc.display + (f" ({acc.email})" if acc.email else "")
        d = Gtk.MessageDialog(transient_for=self.dialog_parent(), modal=True,
                              message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.YES_NO,
                              text=f"Bỏ theo dõi {who}?")
        d.format_secondary_text("Widget chỉ ngừng hiển thị tài khoản này: không đăng xuất, không xoá file đăng nhập.")
        ok = d.run() == Gtk.ResponseType.YES
        d.destroy()
        if not ok:
            return
        self.accounts.remove(acc)
        try:
            self.official_path(acc).unlink()
        except Exception:
            pass
        self.save_settings()
        self.area.queue_draw()
        self.rebuild_settings()

    def move_account(self, acc, delta):
        if acc not in self.accounts:
            return
        i = self.accounts.index(acc)
        j = i + delta
        if not 0 <= j < len(self.accounts):
            return
        self.accounts.insert(j, self.accounts.pop(i))
        self.save_settings()
        self.area.queue_draw()
        self.rebuild_settings()

    def delete_account(self, acc):
        who = acc.display + (f" ({acc.email})" if acc.email else "")
        if is_widget_account_dir(acc.dir):
            what = f"Xoá thư mục đăng nhập:\n{acc.config_dir}"
        else:
            what = f"Xoá file đăng nhập:\n{acc.cred_path}"
        warn = ""
        if not acc.dir:
            cli = "Codex CLI" if acc.is_codex else "Claude Code"
            warn = f"\n\nĐây là đăng nhập mặc định của {cli} trên máy này: {cli} cũng sẽ bị đăng xuất."
        parent = self.dialog_parent()
        d = Gtk.MessageDialog(transient_for=parent, modal=True, message_type=Gtk.MessageType.WARNING,
                              buttons=Gtk.ButtonsType.YES_NO, text=f"Xoá tài khoản {who}?")
        d.format_secondary_text("• Đăng xuất tài khoản này trên máy\n• Bỏ theo dõi trên widget\n• " + what + warn
                                + "\n\nKhông hoàn tác được. Muốn dùng lại phải đăng nhập lại.")
        d.set_default_response(Gtk.ResponseType.NO)
        ok = d.run() == Gtk.ResponseType.YES
        d.destroy()
        if not ok:
            return
        err = delete_login(acc)
        if err:
            self.info(f"Không xoá được file đăng nhập: {err}\n\nTài khoản vẫn được theo dõi.", parent)
            return
        if acc in self.accounts:
            self.accounts.remove(acc)
        try:
            self.official_path(acc).unlink()
        except Exception:
            pass
        self.save_settings()
        self.area.queue_draw()
        self.rebuild_settings()

    @staticmethod
    def status_text(a):
        if a.need_login:
            if a.login_launched:
                return "Đang chờ đăng nhập trong Terminal…", C_YELLOW
            return "Chưa đăng nhập" + (f" ({a.error})" if a.error else ""), C_RED
        if a.fetching and not a.email:
            return "Đang tải…", C_TEXT
        if a.error:
            return f"Lỗi: {a.error}" + (f" · {a.email}" if a.email else ""), C_RED
        if a.email:
            plan = (a.data or {}).get("plan")
            return f"Đã đăng nhập: {a.email}" + (f" · {plan}" if plan else ""), C_TEXT
        return ("Đã đăng nhập" if a.data else "Chưa có số liệu"), C_TEXT

    # ----- settings window -----
    def open_settings(self):
        if self.settings_win is not None:
            raise_window(self.settings_win)
            return
        w = Gtk.Window(title="Cài đặt tài khoản - Claude Usage Widget")
        w.set_default_size(480, -1)
        w.set_resizable(True)
        w.set_keep_above(True)
        w.set_position(Gtk.WindowPosition.CENTER)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        # everything but the bottom buttons scrolls, so the window can be made shorter by dragging
        body_scroll = Gtk.ScrolledWindow()
        smooth_wheel(body_scroll)
        body_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        body_scroll.set_propagate_natural_height(True)
        body_scroll.set_max_content_height(max(260, work_area_height() - 150))
        body_scroll.set_min_content_height(160)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_border_width(16)
        title = Gtk.Label(xalign=0)
        title.set_markup("<b><big>Tài khoản đang theo dõi</big></b>")
        root.pack_start(title, False, False, 0)
        intro = Gtk.Label(label="Mỗi tài khoản lưu đăng nhập trong thư mục riêng. Widget tự làm mới phiên đăng nhập khi hết hạn.",
                          xalign=0)
        intro.set_line_wrap(True)
        intro.set_max_width_chars(60)
        root.pack_start(intro, False, False, 0)

        self.settings_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.pack_start(self.settings_list, False, False, 4)

        btns = Gtk.Box(spacing=8)
        b = Gtk.Button(label="+ Thêm tài khoản Claude")
        b.connect("clicked", lambda *_: self.add_account("claude"))
        btns.pack_start(b, False, False, 0)
        b = Gtk.Button(label="+ Thêm tài khoản ChatGPT")
        b.connect("clicked", lambda *_: self.add_account("codex"))
        btns.pack_start(b, False, False, 0)

        note = Gtk.Label(xalign=0)
        note.set_markup("<small>ChatGPT: widget hiện limit Codex (5 giờ và tuần) của gói ChatGPT Plus/Pro/Business. "
                        "OpenAI không cung cấp số tin nhắn chat còn lại trên chatgpt.com.</small>")
        note.set_line_wrap(True)
        note.set_max_width_chars(60)
        root.pack_start(note, False, False, 0)

        size_row = Gtk.Box(spacing=8)
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>Kích thước hiển thị của widget</b>")
        size_row.pack_start(lbl, True, True, 0)
        combo = Gtk.ComboBoxText()
        for v in SCALES:
            combo.append_text(scale_text(v))
        idx = next((i for i, v in enumerate(SCALES) if abs(v - self.scale) < 0.001), -1)
        if idx >= 0:
            combo.set_active(idx)
        combo.connect("changed", lambda c: c.get_active() >= 0 and self.set_scale(SCALES[c.get_active()]))
        size_row.pack_end(combo, False, False, 0)
        root.pack_start(size_row, False, False, 8)

        cols_row = Gtk.Box(spacing=8)
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>Bố cục</b> (số cột tài khoản khi mở rộng)")
        cols_row.pack_start(lbl, True, True, 0)
        cols = Gtk.ComboBoxText()
        for c in COLUMN_CHOICES:
            cols.append_text(columns_text(c))
        cols.set_active(COLUMN_CHOICES.index(self.settings["columns"]))
        cols.connect("changed", lambda c: c.get_active() >= 0 and self.set_columns(COLUMN_CHOICES[c.get_active()]))
        self.settings_cols_combo = cols
        cols_row.pack_end(cols, False, False, 0)
        root.pack_start(cols_row, False, False, 0)

        ring_row = Gtk.Box(spacing=8)
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>Limit hiển thị khi thu gọn</b> (tài khoản Claude)")
        ring_row.pack_start(lbl, True, True, 0)
        ring = Gtk.ComboBoxText()
        ring.set_tooltip_text("Vòng tròn của mỗi tài khoản Claude khi widget thu gọn (và trên thanh trên cùng) "
                              "sẽ hiện limit này. Tài khoản ChatGPT luôn hiện limit cao nhất.")
        choices = self.ring_choices()
        for _k, text in choices:
            ring.append_text(text)
        cur = self.settings.get("ring_limit") or ""
        ring.set_active(next((i for i, (k, _t) in enumerate(choices) if k == cur), 0))
        ring.connect("changed", lambda c: c.get_active() >= 0 and self.set_ring_limit(choices[c.get_active()][0]))
        ring_row.pack_end(ring, False, False, 0)
        root.pack_start(ring_row, False, False, 0)

        bar = Gtk.CheckButton(label="Hiện usage trên thanh trên cùng của Ubuntu")
        bar.set_tooltip_text("Lần đầu bật cần đăng xuất rồi đăng nhập lại. Cần Ubuntu 24.04 trở lên.")
        bar.set_active(self.mi_bar.get_active())

        def on_bar(b):
            # same as the right-click menu item (which shows errors and reverts itself)
            if b.get_active() != self.mi_bar.get_active():
                self.mi_bar.set_active(b.get_active())
            if b.get_active() != self.mi_bar.get_active():
                b.set_active(self.mi_bar.get_active())
        bar.connect("toggled", on_bar)
        root.pack_start(bar, False, False, 0)

        body_scroll.add(root)
        outer.pack_start(body_scroll, True, True, 0)
        outer.pack_start(Gtk.Separator(), False, False, 0)
        foot = Gtk.Box(spacing=8)
        foot.set_border_width(12)
        foot.pack_start(btns, False, False, 4)
        done = Gtk.Button(label="Xong")
        done.connect("clicked", lambda *_: w.destroy())
        foot.pack_end(done, False, False, 4)
        outer.pack_start(foot, False, False, 0)

        w.add(outer)
        w.connect("destroy", self._on_settings_closed)
        self.settings_win = w
        self.rebuild_settings()
        w.show_all()

    def _on_settings_closed(self, *_):
        self.settings_win = None
        self.settings_status = {}
        self.settings_cols_combo = None

    def rebuild_settings(self):
        if self.settings_win is None:
            return
        for c in self.settings_list.get_children():
            self.settings_list.remove(c)
        self.settings_status = {}
        if not self.accounts:
            self.settings_list.pack_start(Gtk.Label(label="Chưa có tài khoản nào. Bấm nút bên dưới để thêm.", xalign=0), False, False, 0)
        for a in self.accounts:
            self.settings_list.pack_start(self.account_row(a), False, False, 0)
        self.settings_list.show_all()
        no_wheel_values(self.settings_win)

    def account_row(self, a):
        frame = Gtk.Frame()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(10)

        top = Gtk.Box(spacing=6)
        name = Gtk.Label(xalign=0)
        name.set_markup(f'<span foreground="#{a.color[3:]}">●</span> <b>{GLib.markup_escape_text(a.provider_name)}</b>')
        top.pack_start(name, True, True, 0)
        b_del = Gtk.Button(label="Xoá tài khoản")
        b_del.get_style_context().add_class("destructive-action")
        b_del.set_tooltip_text("Đăng xuất + bỏ theo dõi + xoá file đăng nhập")
        b_del.connect("clicked", lambda *_: self.delete_account(a))
        top.pack_end(b_del, False, False, 0)
        b_rm = Gtk.Button(label="Bỏ theo dõi")
        b_rm.set_tooltip_text("Chỉ ngừng hiển thị, giữ nguyên đăng nhập")
        b_rm.connect("clicked", lambda *_: self.remove_account(a))
        top.pack_end(b_rm, False, False, 0)
        b_lg = Gtk.Button(label="Đăng nhập lại" if has_login(a) else "Đăng nhập")
        b_lg.connect("clicked", lambda *_: self.start_login(a))
        top.pack_end(b_lg, False, False, 0)
        # change the order (widget and top bar follow it)
        idx = self.accounts.index(a) if a in self.accounts else 0
        for label, delta, tip, off in (("▼", 1, "Chuyển xuống dưới", idx >= len(self.accounts) - 1),
                                       ("▲", -1, "Chuyển lên trên", idx <= 0)):
            b_mv = Gtk.Button(label=label)
            b_mv.set_tooltip_text(tip)
            b_mv.set_sensitive(not off)
            b_mv.connect("clicked", lambda _b, d=delta: self.move_account(a, d))
            top.pack_end(b_mv, False, False, 0)
        box.pack_start(top, False, False, 0)

        status = Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        status.set_max_width_chars(60)
        self.settings_status[a] = status
        self._set_status_label(a, status)
        box.pack_start(status, False, False, 0)

        name_row = Gtk.Box(spacing=8)
        name_row.pack_start(Gtk.Label(label="Tên hiển thị"), False, False, 0)
        entry = Gtk.Entry()
        entry.set_text(a.name or "")
        entry.set_placeholder_text(f"Tuỳ chọn, ví dụ: Cá nhân, Công ty (để trống: {a.provider_name})")
        entry.set_hexpand(True)

        def on_name(e, acc=a):
            acc.name = e.get_text().strip() or None
            self.save_settings()
            self.area.queue_draw()
        entry.connect("changed", on_name)
        name_row.pack_start(entry, True, True, 0)
        box.pack_start(name_row, False, False, 0)

        d = Gtk.Label(xalign=0)
        d.set_markup(f"<small>Thư mục đăng nhập: {GLib.markup_escape_text(str(a.config_dir))}</small>")
        d.set_line_wrap(True)
        d.set_max_width_chars(60)
        d.set_selectable(True)
        box.pack_start(d, False, False, 0)
        frame.add(box)
        return frame

    def _set_status_label(self, a, label):
        text, col = self.status_text(a)
        hexcol = "#%02X%02X%02X" % tuple(int(c * 255) for c in col[:3])
        if col in (C_TEXT,):
            label.set_text(text)
        else:
            label.set_markup(f'<span foreground="{hexcol}">{GLib.markup_escape_text(text)}</span>')

    def refresh_settings_status(self):
        for a, label in list(self.settings_status.items()):
            self._set_status_label(a, label)

    # ----- input -----
    def hit(self, x, y):
        x, y = x / self.scale, y / self.scale
        for name, (rx, ry, rw, rh) in self.hits.items():
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return name
        return None

    def on_press(self, _w, ev):
        if ev.button == 3:
            self.menu.popup_at_pointer(ev)
            return True
        if ev.button != 1 or ev.type != Gdk.EventType.BUTTON_PRESS:
            return True
        name = self.hit(ev.x, ev.y)
        if name == "close":
            if top_bar_running():
                self.hide()   # keep running for the top bar; menu "Thoát" quits
            else:
                self.destroy()
        elif name == "reload":
            self.fetch_all(manual=True)
        elif name == "settings":
            self.open_settings()
        elif name == "update":
            self.open_update_dialog()
        elif name in ("add:claude", "add:codex"):
            self.add_account(name[4:])
        elif name and name.startswith("login:"):
            acc = next((a for a in self.accounts if a.id == name[6:]), None)
            if acc:
                self.start_login(acc)
        elif name and name.startswith("resets:"):
            open_url(CODEX_USAGE_PAGE)
        elif name and name.startswith("term:"):
            acc = next((a for a in self.accounts if a.id == name[5:]), None)
            if acc and not open_session_terminal(acc):
                self.info("Không tìm thấy Terminal trên máy này.")
        elif name == "min":
            self.settings["collapsed"] = not self.settings["collapsed"]
            self.save_settings()
            self.area.queue_draw()
        else:
            self.begin_move_drag(ev.button, int(ev.x_root), int(ev.y_root), ev.time)
        return True

    def on_motion(self, _w, ev):
        name = self.hit(ev.x, ev.y)
        if name != self.hover:
            self.hover = name
            win = self.area.get_window()
            if win:
                cur = Gdk.Cursor.new_from_name(win.get_display(), "pointer") if name else None
                win.set_cursor(cur)
            self.area.queue_draw()
        return False

    def on_leave(self, *_):
        if self.hover:
            self.hover = None
            self.area.queue_draw()
        return False

    def on_tooltip(self, _w, x, y, _kb, tooltip):
        tips = {"close": "Tắt widget", "min": "Thu nhỏ / mở rộng", "reload": "Tải lại limit ngay",
                "settings": "Cài đặt: tài khoản đang theo dõi"}
        name = self.hit(x, y)
        if name in tips:
            tooltip.set_text(tips[name])
            return True
        x, y = x / self.scale, y / self.scale
        for (rx, ry, rw, rh), tip in self.tips:
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                tooltip.set_text(tip)
                return True
        return False

    # ----- drawing helpers -----
    def layout(self, cr, text, size, bold=False, maxw=None):
        lay = PangoCairo.create_layout(cr)
        fd = Pango.FontDescription("Sans")
        fd.set_absolute_size(size * Pango.SCALE)
        if bold:
            fd.set_weight(Pango.Weight.SEMIBOLD)
        lay.set_font_description(fd)
        lay.set_text(text, -1)
        if maxw is not None:
            lay.set_width(int(max(1, maxw) * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        return lay

    def text(self, cr, text, x, y, size, color, bold=False, maxw=None, right=False, vcenter_h=None):
        lay = self.layout(cr, text, size, bold, maxw)
        w, h = lay.get_pixel_size()
        if right:
            x -= w
        if vcenter_h is not None:
            y += (vcenter_h - h) / 2
        cr.set_source_rgba(*color)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, lay)
        return w, h

    def measure(self, cr, text, size, bold=False):
        return self.layout(cr, text, size, bold).get_pixel_size()

    @staticmethod
    def rounded(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def button(self, cr, name, icon, x, y, size=11):
        self.hits[name] = (x, y, 20, 20)
        if self.hover == name:
            cr.set_source_rgba(*(C_HOVER_X if name == "close" else C_HOVER))
            self.rounded(cr, x, y, 20, 20, 4)
            cr.fill()
        busy = any(a.fetching for a in self.accounts)
        alpha = 0.35 if (name == "reload" and busy) else 1.0
        col = (C_TITLE[0], C_TITLE[1], C_TITLE[2], 0.7 * alpha)
        w, h = self.measure(cr, icon, size)
        self.text(cr, icon, x + (20 - w) / 2, y + (20 - h) / 2, size, col)

    def pill(self, cr, name, label, x, y, color, hover_color):
        tw, th = self.measure(cr, label, 12, True)
        bw, bh = tw + 24, 28
        self.hits[name] = (x, y, bw, bh)
        cr.set_source_rgba(*rgba(hover_color if self.hover == name else color))
        self.rounded(cr, x, y, bw, bh, 6)
        cr.fill()
        self.text(cr, label, x + 12, y + (bh - th) / 2, 12, C_WHITE, bold=True)
        return bh

    def ring(self, cr, x, y, pct, has_data=True):
        size, st = 26.0, 3.0
        r, cx, cy = (size - st) / 2, x + size / 2, y + size / 2
        cr.set_line_width(st)
        cr.set_source_rgba(*C_TRACK)
        cr.new_sub_path()
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        p = max(0.0, min(100.0, pct))
        if has_data and p > 0:
            cr.set_source_rgba(*pct_color(pct))
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + p / 100 * 2 * math.pi)
            cr.stroke()
        t = f"{pct:.0f}" if has_data else "–"
        w, h = self.measure(cr, t, 9, True)
        self.text(cr, t, cx - w / 2, cy - h / 2, 9, C_WHITE, True)

    def dot(self, cr, x, y, color):
        cr.set_source_rgba(*rgba(color))
        cr.new_sub_path()
        cr.arc(x + 4, y + 4, 4, 0, 2 * math.pi)
        cr.fill()

    # ----- draw -----
    def on_draw(self, _w, cr):
        self.hits, self.tips = {}, []
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        collapsed = self.settings["collapsed"] and not any(a.need_login for a in self.accounts)
        s = self.scale
        cr.scale(s, s)   # everything below is drawn in unscaled units
        # content is drawn into a group first, so the card behind it can be sized to fit
        cr.push_group()
        w, h = self.draw_collapsed(cr) if collapsed else self.draw_expanded(cr)
        content = cr.pop_group()
        self.card(cr, w, h)
        cr.set_source(content)
        cr.paint()
        sw, sh = int(math.ceil(w * s)), int(math.ceil(h * s))
        cur_w, cur_h = self.area.get_allocated_width(), self.area.get_allocated_height()
        if (sw, sh) != (cur_w, cur_h):
            GLib.idle_add(self.apply_size, sw, sh)
        return False

    @property
    def scale(self):
        try:
            return max(0.5, min(2.5, float(self.settings.get("scale") or 1.0)))
        except (TypeError, ValueError):
            return 1.0

    def set_scale(self, s):
        if abs(s - self.scale) < 0.001:
            return
        self.settings["scale"] = s
        for item, v in self.size_items:
            item.handler_block_by_func(self.on_size_item)
            item.set_active(abs(v - s) < 0.001)
            item.handler_unblock_by_func(self.on_size_item)
        self.save_settings()
        self.area.queue_draw()

    def on_size_item(self, item, value):
        if item.get_active():
            self.set_scale(value)
        elif abs(value - self.scale) < 0.001:
            item.set_active(True)   # keep the current size ticked

    # ----- grid of the expanded view -----
    def set_columns(self, c):
        if c not in COLUMN_CHOICES or c == self.settings["columns"]:
            return
        self.settings["columns"] = c   # saved to settings.json: the top-bar popup uses the same grid
        for item, v in self.column_items:
            item.handler_block_by_func(self.on_columns_item)
            item.set_active(v == c)
            item.handler_unblock_by_func(self.on_columns_item)
        if self.settings_cols_combo is not None and self.settings_cols_combo.get_active() != COLUMN_CHOICES.index(c):
            self.settings_cols_combo.set_active(COLUMN_CHOICES.index(c))
        self.save_settings()
        self.area.queue_draw()

    def on_columns_item(self, item, value):
        if item.get_active():
            self.set_columns(value)
        elif value == self.settings["columns"]:
            item.set_active(True)   # keep the current choice ticked

    def work_area(self):
        """Usable area (below the top bar) of the monitor the widget is on."""
        display = self.get_screen().get_display()
        win = self.get_window()
        mon = (display.get_monitor_at_window(win) if win else None) or display.get_primary_monitor() \
            or display.get_monitor(0)
        return mon.get_workarea()

    def grid_columns(self):
        """Account columns: the setting (0 = automatic), never more than the accounts, and never wider
        than 95 % of the screen at the current display size."""
        n = len(self.accounts)
        if n <= 1:
            return 1
        cols = self.settings["columns"] or auto_columns(n)
        try:
            avail = self.work_area().width * 0.95 / self.scale
            card = WIDTH - 32
            fit = int((avail - 32 + GRID_GAP) // (card + GRID_GAP))
        except Exception:
            fit = cols
        return max(1, min(cols, n, fit))

    def _ensure_scroller(self, on):
        """Put the drawing in a scrolled window while it is taller than the screen, and take it out again."""
        if on == (self.scroller is not None):
            return
        if on:
            self.remove(self.area)
            sc = Gtk.ScrolledWindow()
            smooth_wheel(sc)
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_shadow_type(Gtk.ShadowType.NONE)
            sc.get_style_context().add_class("cuw-scroll")
            sc.add(self.area)   # wrapped in a Gtk.Viewport
            vp = self.area.get_parent()
            if isinstance(vp, Gtk.Viewport):
                vp.set_shadow_type(Gtk.ShadowType.NONE)
            css = Gtk.CssProvider()
            css.load_from_data(b"scrolledwindow.cuw-scroll, scrolledwindow.cuw-scroll viewport "
                               b"{ background-color: transparent; background-image: none; border: none; }")
            for wdg in (sc, vp):
                if wdg is not None:
                    wdg.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.add(sc)
            self.scroller = sc
            sc.show_all()
        else:
            sc, self.scroller = self.scroller, None
            vp = self.area.get_parent()
            vp.remove(self.area)
            self.remove(sc)
            sc.destroy()
            self.add(self.area)
            self.area.show()

    def apply_size(self, w, h):
        try:
            wa = self.work_area()
        except Exception:
            wa = None
        cap = int(wa.height * 0.88) if wa else h
        self._ensure_scroller(h > cap)
        self.area.set_size_request(w, h)
        if self.scroller is not None:
            vh = min(h, cap)
            self.scroller.set_max_content_height(-1)   # GTK warns when min > max, even for a moment
            self.scroller.set_min_content_height(vh)
            self.scroller.set_max_content_height(vh)
            self.scroller.set_min_content_width(w)
            self.resize(w, vh)
        else:
            self.resize(w, h)
        # a grid that got wider must not run off the right / bottom edge of the screen
        if wa:
            x, y = self.get_position()
            nx = max(wa.x, min(x, wa.x + wa.width - w))
            ny = max(wa.y, min(y, wa.y + wa.height - min(h, cap)))
            if (nx, ny) != (x, y):
                self.move(nx, ny)
        return False

    def card(self, cr, w, h):
        self.rounded(cr, 0.5, 0.5, w - 1, h - 1, 12)
        cr.set_source_rgba(*C_BG)
        cr.fill_preserve()
        cr.set_source_rgba(*C_BORDER)
        cr.set_line_width(1)
        cr.stroke()

    def draw_expanded(self, cr):
        pad = 16
        cols = self.grid_columns()
        cw = WIDTH - 2 * pad   # one account card, as wide as the single-column widget's content
        W = 2 * pad + cols * cw + (cols - 1) * GRID_GAP
        y = 12
        bx_close = W - pad - 14
        bx_min = bx_close - 24
        bx_reload = bx_min - 24
        bx_settings = bx_reload - 26
        self.text(cr, "Plan usage limits", pad, y, 12.5, C_TITLE, maxw=bx_settings - pad - 8, vcenter_h=20)
        self.button(cr, "settings", "⚙", bx_settings, y, 13)
        self.button(cr, "reload", "⟳", bx_reload, y, 13)
        self.button(cr, "min", "—", bx_min, y)
        self.button(cr, "close", "✕", bx_close, y)
        y += 32
        y = self.draw_update_banner(cr, y, W, pad)

        now = datetime.now().astimezone()
        if not self.accounts:
            self.text(cr, "Chưa theo dõi tài khoản nào.", pad, y, 12, C_TITLE)
            y += 20
            self.pill(cr, "add:claude", "+ Claude", pad, y + 4, "#FFD97757", "#FFE08A6E")
            bx = pad + self.hits["add:claude"][2] + 8
            y += self.pill(cr, "add:codex", "+ ChatGPT", bx, y + 4, "#FF10A37F", "#FF1DBF95") + 4
        # accounts in rows of `cols` cards, top-aligned; the separator line goes between rows only
        for r in range(0, len(self.accounts), cols):
            if r > 0:
                cr.set_source_rgba(*C_SEP)
                cr.rectangle(pad, y + 8, W - 2 * pad, 1)
                cr.fill()
                y += 21
            bottom = y
            for j, a in enumerate(self.accounts[r:r + cols]):
                bottom = max(bottom, self.draw_account_at(cr, a, y, j * (cw + GRID_GAP), pad, now))
            y = bottom

        y += 10
        cr.set_source_rgba(*C_SEP)
        cr.rectangle(pad, y, W - 2 * pad, 1)
        cr.fill()
        y += 1 + 8
        self.text(cr, "Token Claude Code trên máy này", pad, y, 10, C_DIM)
        y += 14
        today, week = self.local
        self.text(cr, f"Hôm nay {fmt_tokens(today)} · 7 ngày {fmt_tokens(week)}", pad, y, 11, C_TEXT)
        y += 15 + 12
        return W, y

    def draw_account_at(self, cr, a, y, off, pad, now):
        """Draw one account card shifted `off` px to the right (a grid column): it is drawn as in the
        single-column widget, and the click / tooltip areas it adds are moved by the same amount."""
        keys = set(self.hits)
        n_tips = len(self.tips)
        cr.save()
        cr.translate(off, 0)
        try:
            end = self.draw_account(cr, a, y, WIDTH, pad, now)
        finally:
            cr.restore()
        if off:
            for k in set(self.hits) - keys:
                x0, y0, w0, h0 = self.hits[k]
                self.hits[k] = (x0 + off, y0, w0, h0)
            self.tips[n_tips:] = [((x0 + off, y0, w0, h0), t) for (x0, y0, w0, h0), t in self.tips[n_tips:]]
        return end

    def draw_account(self, cr, a, y, W, pad, now):
        # header: ● name  sub ............ email
        email = a.email or ("chưa đăng nhập" if a.need_login else "")
        right = W - pad
        # ">_" opens a terminal running claude / codex as this account
        self.button(cr, "term:" + a.id, ">_", right - 20, y - 2, 10)
        self.tips.append(((right - 20, y - 2, 20, 20),
                          "Mở terminal " + ("Codex" if a.is_codex else "Claude Code") + " bằng tài khoản này"))
        right -= 26
        ew = 0
        if email:
            ew, _ = self.text(cr, email, right, y, 10.5, C_DIM, maxw=160, right=True, vcenter_h=16)
            ew = min(ew, 160) + (W - pad - right)
            if a.email:
                self.tips.append(((right - ew + (W - pad - right), y, ew - (W - pad - right), 16), a.email))
        self.dot(cr, pad, y + 4, a.color)
        nw, _ = self.text(cr, a.display, pad + 14, y, 12, C_WHITE, bold=True, maxw=W - 2 * pad - 14 - ew - 12, vcenter_h=16)
        sub = ((a.provider_name + " ") if a.name else "") + ((a.data or {}).get("plan") or "")
        sub = sub.strip()
        if sub:
            room = W - pad - ew - 12 - (pad + 14 + nw + 6)
            if room > 20:
                self.text(cr, sub, pad + 14 + nw + 6, y + 1, 11, C_DIM, maxw=room, vcenter_h=16)
        y += 16 + 9

        bar_w = W - 2 * pad
        wins = (a.data or {}).get("windows") or []
        for win in wins:
            pct, rt = effective(win, now)
            pw, _ = self.text(cr, f"{pct:.0f}%", W - pad, y, 12, C_TITLE, right=True)
            rw, _ = self.text(cr, rt, W - pad - pw - 8, y + 1, 11, C_DIM, right=True) if rt else (0, 0)
            label_max = W - pad - pw - 8 - rw - 8 - pad
            self.text(cr, win.get("label", ""), pad, y, 12.5, C_WHITE, bold=True, maxw=label_max)
            by = y + 17 + 5
            cr.set_source_rgba(*C_TRACK)
            self.rounded(cr, pad, by, bar_w, 4, 2)
            cr.fill()
            fill = max(0.0, min(100.0, pct)) / 100 * bar_w
            if fill >= 4:
                cr.set_source_rgba(*pct_color(pct))
                self.rounded(cr, pad, by, fill, 4, 2)
                cr.fill()
            y += 17 + 5 + 4 + 12
        if wins:
            y -= 4
        resets, soon = reset_info(a.data, now)
        if resets:
            name = "resets:" + a.id
            color = C_YELLOW if soon else C_RESET
            _, rh = self.text(cr, resets, pad, y, 11, color, maxw=W - 2 * pad)
            self.hits[name] = (pad, y, W - 2 * pad, max(rh, 14))
            self.tips.append(((pad, y, W - 2 * pad, max(rh, 14)),
                              "Mở trang Usage của ChatGPT (widget không tự dùng lượt nào)"))
            y += max(rh, 14) + 8

        st, scol = self.account_status(a, now)
        _, sh = self.text(cr, st, pad, y, 10, scol, maxw=W - 2 * pad)
        y += max(sh, 13)
        if a.need_login:
            label = "Mở lại cửa sổ đăng nhập" if a.login_launched else ("Đăng nhập ChatGPT" if a.is_codex else "Đăng nhập Claude")
            colors = ("#FF10A37F", "#FF1DBF95") if a.is_codex else ("#FFD97757", "#FFE08A6E")
            y += 8 + self.pill(cr, "login:" + a.id, label, pad, y + 8, *colors)
        return y

    @staticmethod
    def account_status(a, now):
        if a.fetching:
            return "Đang tải limit…", C_FAINT
        if a.need_login and a.login_launched:
            return "Đang chờ bạn đăng nhập trong Terminal… widget sẽ tự cập nhật.", C_YELLOW
        if a.error:
            return f"Lỗi tải limit: {a.error}", C_RED
        fetched = parse_iso((a.data or {}).get("fetchedAt"))
        if not fetched:
            return "Chưa có số liệu", C_FAINT
        txt, age = age_text(now, fetched)
        return f"Cập nhật {txt} ({fetched.strftime('%H:%M %d/%m')})", (C_YELLOW if age >= 900 else C_FAINT)

    @staticmethod
    def short_name(a):
        s = a.name or (a.email.split("@")[0] if a.email else "") or a.provider_name
        return s if len(s) <= 12 else s[:11] + "…"

    def ring_value(self, a, now):
        """Claude: the limit chosen in the settings (missing on this account: Weekly · all models, else
        the highest). ChatGPT: always its highest limit."""
        want = "max" if a.is_codex else (self.settings.get("ring_limit") or WEEKLY_ALL)
        top, chosen, all_ = 0.0, None, None
        for win in (a.data or {}).get("windows") or []:
            p, _ = effective(win, now)
            top = max(top, p)
            if win.get("label") == want:
                chosen = p
            if win.get("label") == WEEKLY_ALL:
                all_ = p
        if chosen is not None:
            return chosen
        return all_ if all_ is not None and want != "max" else top

    def ring_choices(self):
        """(value, text) pairs for the settings: fixed ones plus every limit name seen on a Claude account."""
        r = [("", "Weekly · all models (mặc định)"), ("Current session", "Current session")]
        for a in self.accounts:
            if a.is_codex:
                continue
            for win in (a.data or {}).get("windows") or []:
                lab = win.get("label")
                if lab and lab != WEEKLY_ALL and all(lab != k for k, _ in r):
                    r.append((lab, lab))
        cur = self.settings.get("ring_limit") or ""
        if cur not in ("", "max") and all(cur != k for k, _ in r):
            r.append((cur, cur))
        r.append(("max", "Cao nhất trong các limit"))
        return r

    def set_ring_limit(self, v):
        if v == self.settings.get("ring_limit"):
            return
        self.settings["ring_limit"] = v   # saved to settings.json: the top bar uses it too
        self.save_settings()
        self.area.queue_draw()

    def draw_collapsed(self, cr):
        H = 36
        title = "Usage"
        tw, _ = self.measure(cr, title, 12.5)
        now = datetime.now().astimezone()
        rings = []
        for a in self.accounts:
            wins = (a.data or {}).get("windows") or []
            tip = a.display + (f" · {a.email}" if a.email else "")
            value = self.ring_value(a, now)
            for win in wins:
                p, _ = effective(win, now)
                tip += f"\n{win.get('label', '')}: {p:.0f}%"
            if not wins:
                tip += "\nChưa có số liệu"
            resets = reset_info(a.data, now)[0]
            if resets:
                tip += "\n" + resets
            rings.append((value, bool(wins), self.short_name(a), "#FF6FD3B4" if a.is_codex else "#FFEBA58E", tip))
        widths = [26 + 5 + self.measure(cr, r[2], 11)[0] + 8 for r in rings]
        W = 14 + tw + 10 + sum(widths) + 4 + 26 + 24 + 20 + 6
        y = 8
        self.text(cr, title, 14, y, 12.5, C_TITLE, vcenter_h=20)
        self.draw_update_dot(cr, 14 + tw + 5, y + 4)
        x = 14 + tw + 10
        for (pct, has, short, col, tip), wdt in zip(rings, widths):
            self.ring(cr, x, (H - 26) / 2, pct, has)
            self.text(cr, short, x + 31, y, 11, rgba(col), vcenter_h=20)
            self.tips.append(((x, 0, wdt, H), tip))
            x += wdt
        x += 4
        self.button(cr, "reload", "⟳", x, y, 13)
        self.button(cr, "min", "▢", x + 26, y)
        self.button(cr, "close", "✕", x + 50, y)
        return W, H


VERSION_FILE = CFG_DIR / "widget.version"


def own_version():
    """Fingerprint of this program file, so a newly copied build can tell an older one is running."""
    try:
        with open(SELF_PATH, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return "?"


def is_widget_process(pid):
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    names = {os.path.basename(SELF_PATH).encode(), b"ClaudeUsageWidget", b"claude_usage_widget.py"}
    return any(os.path.basename(a) in names for a in args if a)


def take_over(lock, my_version):
    """Another copy holds the lock. Same build: show its window and return False (we exit).
    Older build (or unknown): stop it and return True once we hold the lock, so double-clicking
    a freshly unzipped copy simply replaces the old one."""
    pid = 0
    for _ in range(20):   # its pid appears only once it has finished starting
        lock.seek(0)
        try:
            pid = int(lock.read().strip() or 0)
        except ValueError:
            pid = 0
        if pid:
            break
        time.sleep(0.1)
    if not pid or not is_widget_process(pid):
        return False
    try:
        running = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        running = ""
    if running == my_version:
        try:
            os.kill(pid, signal.SIGUSR1)   # show the hidden window
        except OSError:
            pass
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for i in range(50):
        time.sleep(0.1)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if i == 30 and is_widget_process(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
    return False


def install_self():
    """Started from somewhere else (a download / an unzipped folder): copy this file to INSTALL_PATH
    and continue from there. Returns only if nothing needed doing or the copy failed."""
    try:
        if os.path.realpath(SELF_PATH) == os.path.realpath(INSTALL_PATH) or not os.path.isfile(SELF_PATH):
            return
        os.makedirs(os.path.dirname(INSTALL_PATH), exist_ok=True)
        tmp = INSTALL_PATH + ".new"
        shutil.copyfile(SELF_PATH, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, INSTALL_PATH)
    except OSError:
        return   # keep running from where it is
    os.execv(PYTHON, [PYTHON, INSTALL_PATH] + sys.argv[1:])


def main():
    install_self()
    # --background: started hidden by the top-bar extension, only keeps the numbers up to date
    background = "--background" in sys.argv[1:]
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    my_version = own_version()
    lock = open(LOCK_FILE, "a+")   # "a+": a second instance must not wipe the pid before failing
    # --wait-pid=N: started by an older copy that just installed this update and is exiting
    waiting = any(x.startswith("--wait-pid=") for x in sys.argv[1:])
    got = False
    for i in range(150 if waiting else 1):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
            break
        except OSError:
            if waiting:
                time.sleep(0.1)
    if not got:
        # an update hands over even when hidden: the old copy may not have exited in time
        if (background and not waiting) or not take_over(lock, my_version):
            sys.exit(0)
    try:
        VERSION_FILE.write_text(my_version, encoding="utf-8")
    except OSError:
        pass
    # drop the previous run's pid at once; publish ours only after the signal handlers exist
    # (installed in Widget.__init__), since SIGUSR1/2 would otherwise terminate us
    lock.seek(0)
    lock.truncate()
    lock.flush()
    if not background:
        try:
            (CFG_DIR / "stopped").unlink()   # opened by the user: the top bar may restart it again
        except OSError:
            pass
    w = Widget()
    lock.write(str(os.getpid()))
    lock.flush()
    # a command for this start came on the command line: the "command" file the top bar wrote
    # for it is stale now (a later SIGUSR1 would act on it again)
    try:
        (CFG_DIR / "command").unlink()
    except OSError:
        pass
    term = next((x[7:] for x in sys.argv[1:] if x.startswith("--term:")), None)
    login = next((x[8:] for x in sys.argv[1:] if x.startswith("--login:")), None)
    if term:
        # started by the top bar only to open a terminal: stay hidden, keep the numbers updating
        GLib.idle_add(w.open_terminal_for, term)
    elif login:
        # started by the top bar's login button: open the login terminal for that account
        acc = next((a for a in w.accounts if a.id == login), None)
        if acc is not None:
            GLib.idle_add(lambda: w.start_login(acc) and False)
        else:
            w.show_all()
    elif "--update" in sys.argv[1:]:
        GLib.idle_add(w.open_update_dialog)
    elif "--settings" in sys.argv[1:]:
        GLib.idle_add(lambda: w.open_settings() and False)
        GLib.timeout_add(2500, w.check_top_bar)
    elif not background:
        w.show_all()
        GLib.timeout_add(2500, w.check_top_bar)
    GLib.timeout_add_seconds(4, maybe_switch_to_x11, w)
    if "--updated" in sys.argv[1:]:
        GLib.timeout_add_seconds(2, lambda: send_notification(APP_TITLE, f"Đã cập nhật lên {APP_VERSION}.") or False)
        if background:
            # hidden (top bar in use): still offer to load the updated top-bar code
            GLib.timeout_add(2500, w.check_top_bar)
    try:
        Gtk.main()
    finally:
        lock.seek(0)
        lock.truncate()
        lock.flush()


if __name__ == "__main__":
    main()
