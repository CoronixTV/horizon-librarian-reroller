#!/usr/bin/env python3
"""
AFK Librarian Villager Trade Reroller for Horizon (via horizon-ctl control socket).

Connects directly to the running Horizon client's local control socket
(%TEMP%\\horizon-control.json on Windows, or $HORIZON_CONTROL / Unix socket),
breaks and replaces a lectern in front of a villager, inspects the librarian's
trades, and stops as soon as a desired trade appears.

How trade reading works on Horizon's Merchant screen:
  1. Exact JSON via slot-650 (fastest & 100% exact): if you carry Emeralds + 1 Book
     in your inventory, clicking each Novice trade row auto-fills slots 600/601 and
     exposes the Enchanted Book's exact `minecraft:stored_enchantments` in slot-650
     (without ever buying or locking the villager).
  2. Automatic Tooltip OCR fallback (works with 0 emeralds / 0 books): clicking each
     trade row's result icon hovers its tooltip, captures a temporary screenshot,
     and reads the enchantment + emerald price via Windows built-in WinRT OCR.

Examples:
    # Dry-run inspect the nearest librarian's current trades:
    python3.15 librarian_reroller.py --inspect

    # Reroll until Mending appears (any price):
    python3.15 librarian_reroller.py --enchant mending

    # Reroll until Mending costs at most 14 emeralds:
    python3.15 librarian_reroller.py --enchant mending --max-price 14

    # Reroll until Unbreaking III (<= 20 em) OR Efficiency V (<= 30 em):
    python3.15 librarian_reroller.py --target unbreaking:3:20 --target efficiency:5:30
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

# Canonical enchantment ID -> common aliases (English + German)
ENCHANT_ALIASES: dict[str, list[str]] = {
    "mending": ["mending", "reparatur"],
    "unbreaking": ["unbreaking", "haltbarkeit"],
    "efficiency": ["efficiency", "effizienz"],
    "fortune": ["fortune", "glück", "glueck"],
    "silk_touch": ["silk touch", "silk_touch", "behutsamkeit"],
    "sharpness": ["sharpness", "schärfe", "schaerfe"],
    "smite": ["smite", "bann"],
    "bane_of_arthropods": ["bane of arthropods", "bane_of_arthropods", "nemesis der gliederfüßer", "nemesis der gliederfuesser"],
    "knockback": ["knockback", "rückstoß", "rueckstoss"],
    "fire_aspect": ["fire aspect", "fire_aspect", "verbrennung"],
    "looting": ["looting", "plünderung", "pluenderung"],
    "sweeping_edge": ["sweeping edge", "sweeping_edge", "schwungkraft"],
    "protection": ["protection", "schutz"],
    "fire_protection": ["fire protection", "fire_protection", "feuerschutz"],
    "feather_falling": ["feather falling", "feather_falling", "federfall"],
    "blast_protection": ["blast protection", "blast_protection", "explosionsschutz"],
    "projectile_protection": ["projectile protection", "projectile_protection", "schusssicher"],
    "respiration": ["respiration", "atmung"],
    "aqua_affinity": ["aqua affinity", "aqua_affinity", "wasseraffinität", "wasseraffinitaet"],
    "thorns": ["thorns", "dornen"],
    "depth_strider": ["depth strider", "depth_strider", "wasserläufer", "wasserlaeufer"],
    "frost_walker": ["frost walker", "frost_walker", "eisläufer", "eislaeufer"],
    "power": ["power", "stärke", "staerke"],
    "punch": ["punch", "schlag"],
    "flame": ["flame", "flamme"],
    "infinity": ["infinity", "unendlichkeit"],
    "luck_of_the_sea": ["luck of the sea", "luck_of_the_sea", "glück des meeres", "glueck des meeres"],
    "lure": ["lure", "köder", "koeder"],
    "loyalty": ["loyalty", "treue"],
    "impaling": ["impaling", "harpune"],
    "riptide": ["riptide", "sog"],
    "channeling": ["channeling", "entladung"],
    "multishot": ["multishot", "mehrfachschuss"],
    "quick_charge": ["quick charge", "quick_charge", "schnellladen"],
    "piercing": ["piercing", "durchschuss"],
    "density": ["density", "dichte"],
    "breach": ["breach", "durchbruch"],
    "wind_burst": ["wind burst", "wind_burst", "windstoß", "windstoss"],
    "curse_of_binding": ["curse of binding", "binding_curse", "curse_of_binding", "fluch der bindung"],
    "curse_of_vanishing": ["curse of vanishing", "vanishing_curse", "curse_of_vanishing", "fluch des verschwindens"],
}

# Roman numerals + common Minecraft pixel-font OCR confusions (e.g. II -> 11, III -> 111, IV -> 1V)
LEVEL_TOKENS: dict[str, int] = {
    "i": 1, "1": 1, "l": 1, "|": 1,
    "ii": 2, "2": 2, "11": 2, "ll": 2, "il": 2, "li": 2, "1i": 2, "i1": 2,
    "iii": 3, "3": 3, "111": 3, "lll": 3, "i11": 3, "11i": 3, "ii1": 3, "1ii": 3,
    "ill": 3, "iil": 3, "lii": 3, "lli": 3, "lil": 3, "ili": 3,
    "iv": 4, "4": 4, "1v": 4, "lv": 4,
    "v": 5, "5": 5,
}
INT_TO_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V"}

AXE_PRIORITY = [
    "minecraft:netherite_axe",
    "minecraft:diamond_axe",
    "minecraft:iron_axe",
    "minecraft:golden_axe",
    "minecraft:stone_axe",
    "minecraft:copper_axe",
    "minecraft:wooden_axe",
]

# Persistent PowerShell WinRT OCR + C# Purple-Border Tooltip Isolator + Minecraft 5x7 digit reader
# Protocol per line on stdin: "<path>|<gui_w>|<gui_h>|<left_pos>|<top_pos>|<row>"
PS_OCR_WORKER = r"""
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$helperCode = @'
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;

public static class HorizonTooltipHelper {
    public static byte[] ExtractTooltipPng(Bitmap src, int x0, int y0, int w, int h) {
        int maxW = Math.Min(w, src.Width - x0);
        int maxH = Math.Min(h, src.Height - y0);
        if (maxW <= 12 || maxH <= 12) return null;

        int minX = maxW, minY = maxH, maxX = -1, maxY = -1;
        // Locate tooltip via its unique purple border (top ~44,8,99 to bottom ~31,8,58)
        for (int y = 0; y < maxH; y++) {
            for (int x = 0; x < maxW; x++) {
                Color c = src.GetPixel(x0 + x, y0 + y);
                if (c.B >= 50 && c.R >= 22 && c.R <= 115 && c.G <= 25 && (c.B - c.R) >= 20) {
                    if (x < minX) minX = x;
                    if (x > maxX) maxX = x;
                    if (y < minY) minY = y;
                    if (y > maxY) maxY = y;
                }
            }
        }
        if (maxX <= minX + 10 || maxY <= minY + 10) return null;

        int padBorder = 4;
        minX = Math.Min(maxX, minX + padBorder);
        minY = Math.Min(maxY, minY + padBorder);
        maxX = Math.Max(minX, maxX - padBorder);
        maxY = Math.Max(minY, maxY - padBorder);

        int tw = maxX - minX + 1;
        int th = maxY - minY + 1;
        int pad = 28;
        using (Bitmap clean = new Bitmap(tw + pad * 2, th + pad * 2)) {
            using (Graphics g = Graphics.FromImage(clean)) {
                g.Clear(Color.White);
            }
            for (int y = 0; y < th; y++) {
                for (int x = 0; x < tw; x++) {
                    Color c = src.GetPixel(x0 + minX + x, y0 + minY + y);
                    // Keep bright tooltip text (#AAAAAA gray, #55FFFF aqua, #FFFF55 yellow, #FF5555 red, #FFFFFF white)
                    bool isText = (c.R >= 140 && c.G >= 140 && c.B >= 140)
                               || (c.G >= 180 && c.B >= 180)
                               || (c.R >= 180 && c.G >= 180)
                               || (c.R >= 180 && c.G >= 55 && c.B >= 55);
                    if (isText) {
                        clean.SetPixel(x + pad, y + pad, Color.Black);
                    }
                }
            }
            using (Bitmap scaled = new Bitmap(clean.Width * 2, clean.Height * 2)) {
                using (Graphics g = Graphics.FromImage(scaled)) {
                    g.InterpolationMode = InterpolationMode.HighQualityBicubic;
                    g.Clear(Color.White);
                    g.DrawImage(clean, 0, 0, scaled.Width, scaled.Height);
                }
                using (MemoryStream ms = new MemoryStream()) {
                    scaled.Save(ms, ImageFormat.Png);
                    return ms.ToArray();
                }
            }
        }
    }
}
'@
Add-Type -TypeDefinition $helperCode -ReferencedAssemblies System.Drawing
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($op, $type) {
    $m = $asTaskGeneric.MakeGenericMethod($type)
    $t = $m.Invoke($null, @($op))
    $t.Wait(-1) | Out-Null
    return $t.Result
}
$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
[Console]::Out.WriteLine("READY")
[Console]::Out.Flush()
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line -or $line -eq "QUIT") { break }
    try {
        $parts = $line.Split('|')
        $path = $parts[0]
        $guiW = [double]$parts[1]; $guiH = [double]$parts[2]
        $leftPos = [double]$parts[3]; $topPos = [double]$parts[4]
        $row = [int]$parts[5]
        $src = [System.Drawing.Bitmap]::new($path)
        $scaleX = $src.Width / $guiW
        $scaleY = $src.Height / $guiH

        # 1. Sample 7-row bitmap across Buy-A base price (dx=0..18) + adjusted price (dx=19..34)
        #    'W' = white digit pixel, 'R' = red strikethrough pixel, '.' = other
        $gx0 = $leftPos + 8.0
        $gy0 = $topPos + 28.0 + 20.0 * $row
        $grid = @()
        for ($dy = 0; $dy -lt 7; $dy++) {
            $sb = New-Object System.Text.StringBuilder
            for ($dx = 0; $dx -le 34; $dx++) {
                $px = [Math]::Min($src.Width - 1, [Math]::Max(0, [int](($gx0 + $dx) * $scaleX + $scaleX * 0.45)))
                $py = [Math]::Min($src.Height - 1, [Math]::Max(0, [int](($gy0 + $dy) * $scaleY + $scaleY * 0.45)))
                $c = $src.GetPixel($px, $py)
                if ($c.R -ge 248 -and $c.G -ge 248 -and $c.B -ge 248) { [void]$sb.Append('W') }
                elseif ($c.R -ge 150 -and $c.G -lt 100 -and $c.B -lt 100) { [void]$sb.Append('R') }
                else { [void]$sb.Append('.') }
            }
            $grid += $sb.ToString()
        }

        # 2. Extract isolated 2x-upscaled black-on-white tooltip box (falls back to raw crop if no tooltip border)
        $tx0 = [Math]::Max(0, [int]([Math]::Floor(($leftPos + 88.0) * $scaleX)))
        $ty0 = [Math]::Max(0, [int]([Math]::Floor(($topPos - 15.0) * $scaleY)))
        $tw = [Math]::Min($src.Width - $tx0, [int]([Math]::Ceiling(260.0 * $scaleX)))
        $th = [Math]::Min($src.Height - $ty0, [int]([Math]::Ceiling(150.0 * $scaleY)))
        $bytes = [HorizonTooltipHelper]::ExtractTooltipPng($src, $tx0, $ty0, $tw, $th)
        if ($null -eq $bytes) {
            $rect = [System.Drawing.Rectangle]::new($tx0, $ty0, $tw, $th)
            $crop = $src.Clone($rect, $src.PixelFormat)
            $ms = New-Object System.IO.MemoryStream
            $crop.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
            $bytes = $ms.ToArray()
            $ms.Dispose(); $crop.Dispose()
        }
        $src.Dispose()
        $ras = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
        $dw = [Windows.Storage.Streams.DataWriter]::new($ras)
        $dw.WriteBytes($bytes)
        $null = Await ($dw.StoreAsync()) ([UInt32])
        $ras.Seek(0)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $lines = @($res.Lines | ForEach-Object { $_.Text })
        $outObj = @{ lines = $lines; count_grid = $grid }
        $json = ConvertTo-Json -Compress -InputObject $outObj
        [Console]::Out.WriteLine($json)
        [Console]::Out.Flush()
    } catch {
        $err = ConvertTo-Json -Compress -InputObject @{ error = $_.Exception.Message }
        [Console]::Out.WriteLine($err)
        [Console]::Out.Flush()
    }
}
"""

# Vanilla Minecraft 5x7 digit templates (row-major strings)
MC_DIGIT_TEMPLATES: dict[str, list[str]] = {
    "0": [
        ".###.",
        "#...#",
        "#..##",
        "#.#.#",
        "##..#",
        "#...#",
        ".###.",
    ],
    "1": [
        "..#..",
        ".##..",
        "..#..",
        "..#..",
        "..#..",
        "..#..",
        "#####",
    ],
    "2": [
        ".###.",
        "#...#",
        "....#",
        "..##.",
        ".#...",
        "#...#",
        "#####",
    ],
    "3": [
        ".###.",
        "#...#",
        "....#",
        "..##.",
        "....#",
        "#...#",
        ".###.",
    ],
    "4": [
        "...##",
        "..#.#",
        ".#..#",
        "#...#",
        "#####",
        "....#",
        "....#",
    ],
    "5": [
        "#####",
        "#....",
        "####.",
        "....#",
        "....#",
        "#...#",
        ".###.",
    ],
    "6": [
        "..##.",
        ".#...",
        "#....",
        "####.",
        "#...#",
        "#...#",
        ".###.",
    ],
    "7": [
        "#####",
        "#...#",
        "....#",
        "...#.",
        "..#..",
        "..#..",
        "..#..",
    ],
    "8": [
        ".###.",
        "#...#",
        "#...#",
        ".###.",
        "#...#",
        "#...#",
        ".###.",
    ],
    "9": [
        ".###.",
        "#...#",
        "#...#",
        ".####",
        "....#",
        "...#.",
        ".##..",
    ],
}


def _decode_digit_zone(zone: list[str], use_rows: tuple[int, ...]) -> int | None:
    """Decode a cropped 7-row 'W'/'.' bitmap zone into an integer using the specified row indices."""
    if not zone or len(zone) != 7:
        return None
    width = len(zone[0])
    spans: list[tuple[int, int]] = []
    in_span = False
    start = 0
    for x in range(width):
        col_has_ink = any(zone[y][x] == "W" for y in use_rows)
        if col_has_ink and not in_span:
            start = x
            in_span = True
        elif not col_has_ink and in_span:
            spans.append((start, x))
            in_span = False
    if in_span:
        spans.append((start, width))

    if not spans:
        return None

    digits: list[str] = []
    for sx, ex in spans:
        span_w = ex - sx
        if span_w < 2 or span_w > 6:
            continue
        best_digit = None
        best_dist = 999
        for d, tmpl in MC_DIGIT_TEMPLATES.items():
            t_cols = [x for x in range(5) if any(tmpl[y][x] == "#" for y in use_rows)]
            if not t_cols:
                continue
            tx0, tx1 = min(t_cols), max(t_cols) + 1
            t_w = tx1 - tx0
            w_cmp = max(span_w, t_w)
            dist = 0
            for y in use_rows:
                for x in range(w_cmp):
                    a = (zone[y][sx + x] == "W") if x < span_w else False
                    b = (tmpl[y][tx0 + x] == "#") if x < t_w else False
                    if a != b:
                        dist += 1
            if dist < best_dist:
                best_dist = dist
                best_digit = d
        max_allowed = 2 if len(use_rows) < 7 else 4
        if best_digit is not None and best_dist <= max_allowed:
            digits.append(best_digit)
        else:
            return None

    return int("".join(digits)) if digits else None


def decode_mc_prices(grid: list[str]) -> tuple[int | None, int | None, bool]:
    """
    Decode Buy-A prices from the 7x35 ('W'/'R'/'.') pixel grid.
    Returns (base_price, adjusted_price, has_price_modifier).
    - When unmodified: base_price == adjusted_price, has_price_modifier == False.
    - When discounted or penalized: base_price is the struck-through actual price on the left
      (dx=0..18, decoded from non-struck rows 0,1,2,5,6), and adjusted_price is the modified
      price on the right (dx=19..34).
    """
    if not grid or len(grid) != 7 or len(grid[0]) < 35:
        return None, None, False

    left_zone = [row[:19] for row in grid]
    right_zone = [row[19:] for row in grid]

    red_count = sum(row.count("R") for row in left_zone)
    right_white = sum(row.count("W") for row in right_zone)
    has_modifier = red_count >= 3 or right_white >= 6

    if has_modifier:
        base_price = _decode_digit_zone(left_zone, (0, 1, 2, 5, 6))
        adjusted_price = _decode_digit_zone(right_zone, (0, 1, 2, 3, 4, 5, 6))
        if base_price is None and sum(row.count("W") for row in left_zone) == 0:
            base_price = 1
        return base_price, adjusted_price, True

    base_price = _decode_digit_zone(left_zone, (0, 1, 2, 3, 4, 5, 6))
    if base_price is None and sum(row.count("W") for row in left_zone) == 0:
        base_price = 1  # Minecraft omits '1' on single-item stacks
    return base_price, base_price, False


def normalize_enchant_id(name: str) -> str:
    """Normalize an enchantment name/alias to its bare canonical id (e.g. 'mending')."""
    cleaned = name.strip().lower().removeprefix("minecraft:").replace("-", "_").replace(" ", "_")
    if cleaned in ENCHANT_ALIASES:
        return cleaned
    space_form = name.strip().lower().removeprefix("minecraft:")
    for canon, aliases in ENCHANT_ALIASES.items():
        if space_form in aliases or cleaned in aliases:
            return canon
    return cleaned


@dataclass
class TargetRule:
    enchant: str | None = None      # canonical id, e.g. 'mending'
    min_level: int | None = None    # e.g. 3 for Unbreaking III
    max_price: int | None = None    # max emeralds
    text_match: str | None = None   # case-insensitive substring/regex fallback

    def describe(self) -> str:
        if self.text_match:
            suffix = f" (<= {self.max_price} em)" if self.max_price is not None else ""
            return f"match /{self.text_match}/{suffix}"
        parts = [self.enchant or "any"]
        if self.min_level is not None:
            parts.append(INT_TO_ROMAN.get(self.min_level, str(self.min_level)))
        if self.max_price is not None:
            parts.append(f"<= {self.max_price} emeralds")
        return " ".join(parts)


@dataclass
class ParsedOffer:
    row: int
    raw_text: str
    item: str | None = None
    enchantments: dict[str, int] | None = None
    emerald_cost: int | None = None        # base ("actual") emerald price
    adjusted_cost: int | None = None       # discounted or risen emerald price (if modified)
    has_price_modifier: bool = False
    source: str = "json"

    def summary(self) -> str:
        bits: list[str] = []
        if self.enchantments:
            ench_str = ", ".join(
                f"{k} {INT_TO_ROMAN.get(v, v)}" if v > 1 else k
                for k, v in self.enchantments.items()
            )
            bits.append(f"Book({ench_str})")
        elif self.item:
            bits.append(self.item.removeprefix("minecraft:"))
        elif self.raw_text:
            bits.append(self.raw_text)
        if self.emerald_cost is not None:
            if self.has_price_modifier and self.adjusted_cost is not None and self.adjusted_cost != self.emerald_cost:
                bits.append(f"actual {self.emerald_cost} em (modified {self.adjusted_cost} em)")
            else:
                bits.append(f"{self.emerald_cost} em")
        elif self.adjusted_cost is not None:
            bits.append(f"modified {self.adjusted_cost} em")
        return " - ".join(bits) if bits else "(empty)"


class HorizonError(RuntimeError):
    def __init__(self, message: str, kind: str | None = None, payload: dict[str, Any] | None = None):
        super().__init__(message)
        self.kind = kind
        self.payload = payload or {}


class HorizonClient:
    """Line-oriented client for Horizon's local control socket."""

    def __init__(self, control_path: str | None = None, timeout: float = 35.0):
        self.control_path = control_path or self._default_control_path()
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.fp = None

    @staticmethod
    def _default_control_path() -> str:
        env_path = os.environ.get("HORIZON_CONTROL")
        if env_path:
            return env_path
        if os.name == "nt":
            temp_dir = os.environ.get("TEMP") or os.environ.get("TMP") or "."
            return os.path.join(temp_dir, "horizon-control.json")
        return os.path.join("/tmp", "horizon-control.sock")

    def connect(self) -> None:
        self.close()
        if not os.path.exists(self.control_path):
            raise HorizonError(
                f"Control socket descriptor not found at {self.control_path}. "
                "Make sure Horizon is running with Agent Control enabled."
            )

        if self.control_path.endswith(".json"):
            with open(self.control_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            port = int(cfg["port"])
            token = cfg["token"]
            sock = socket.create_connection(("127.0.0.1", port), timeout=self.timeout)
            self.sock = sock
            self.fp = sock.makefile("rw", encoding="utf-8", newline="\n")
            auth_reply = self._raw_cmd(f"auth {token}")
            if not auth_reply.get("ok"):
                raise HorizonError(f"Control socket auth failed: {auth_reply}")
        else:
            if not hasattr(socket, "AF_UNIX"):
                raise HorizonError("Unix sockets are not supported on this platform; pass a .json control file.")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            sock.connect(self.control_path)
            self.sock = sock
            self.fp = sock.makefile("rw", encoding="utf-8", newline="\n")

    def close(self) -> None:
        if self.fp is not None:
            try:
                self.fp.close()
            except Exception:
                pass
            self.fp = None
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _raw_cmd(self, line: str) -> dict[str, Any]:
        if self.fp is None:
            raise HorizonError("Not connected to Horizon control socket.")
        self.fp.write(line + "\n")
        self.fp.flush()
        raw = self.fp.readline()
        if not raw:
            raise HorizonError("Control socket closed unexpectedly (did the game exit?).")
        return json.loads(raw)

    def cmd(self, line: str) -> dict[str, Any]:
        reply = self._raw_cmd(line)
        if "error" in reply:
            raise HorizonError(str(reply["error"]), kind=reply.get("kind"), payload=reply)
        return reply


class WindowsOcrWorker:
    """Persistent PowerShell WinRT OCR subprocess for fast (<100ms) tooltip reading."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None

    def start(self) -> None:
        if self.proc is not None:
            return
        if os.name != "nt":
            raise HorizonError("Built-in Windows OCR fallback is only available on Windows.")
        self.proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_OCR_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert self.proc.stdout is not None
        ready = self.proc.stdout.readline().strip()
        if ready != "READY":
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise HorizonError(f"Failed to start Windows OCR helper: {ready} {err}")

    def read_trade_row(
        self,
        image_path: str,
        gui_w: float,
        gui_h: float,
        left_pos: float,
        top_pos: float,
        row: int,
    ) -> tuple[list[str], int | None, int | None, bool]:
        self.start()
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(f"{image_path}|{gui_w:.2f}|{gui_h:.2f}|{left_pos:.2f}|{top_pos:.2f}|{row}\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline().strip()
        if not line:
            return [], None, None, False
        data = json.loads(line)
        if isinstance(data, dict) and "error" in data:
            raise HorizonError(f"OCR error: {data['error']}")
        raw_lines = data.get("lines") if isinstance(data, dict) else []
        if isinstance(raw_lines, str):
            lines = [raw_lines]
        elif isinstance(raw_lines, list):
            lines = [str(x) for x in raw_lines]
        else:
            lines = []
        count_grid = data.get("count_grid") if isinstance(data, dict) else None
        if isinstance(count_grid, list):
            base_c, adj_c, modified = decode_mc_prices(count_grid)
        else:
            base_c, adj_c, modified = None, None, False
        return lines, base_c, adj_c, modified

    def close(self) -> None:
        if self.proc is not None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.write("QUIT\n")
                    self.proc.stdin.flush()
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()
            self.proc = None


def beep_alert() -> None:
    """Play an audible notification on Windows (falls back to terminal bell)."""
    try:
        import winsound  # type: ignore
        for freq, dur in [(880, 180), (1175, 180), (1568, 350)]:
            winsound.Beep(freq, dur)
            time.sleep(0.05)
    except Exception:
        print("\a\a\a", end="", flush=True)


def parse_components_enchantments(components: Any) -> dict[str, int]:
    """Extract enchantment_id -> level from Horizon's JSON or SNBT component strings/dicts."""
    enchants: dict[str, int] = {}
    if not components:
        return enchants

    data = components
    if isinstance(components, str):
        try:
            data = json.loads(components)
        except Exception:
            for m in re.finditer(r'["\']?(?:minecraft:)?([a-z_]+)["\']?\s*:\s*(\d+)', components):
                key = normalize_enchant_id(m.group(1))
                if key in ENCHANT_ALIASES:
                    enchants[key] = int(m.group(2))
            return enchants

    if isinstance(data, dict):
        for comp_key in ("minecraft:stored_enchantments", "stored_enchantments", "minecraft:enchantments", "enchantments"):
            sub = data.get(comp_key)
            if isinstance(sub, dict):
                levels = sub.get("levels", sub)
                if isinstance(levels, dict):
                    for k, v in levels.items():
                        if isinstance(v, (int, float)):
                            enchants[normalize_enchant_id(str(k))] = int(v)
    return enchants


def parse_text_for_enchantments(text: str) -> dict[str, int]:
    """Extract enchantments + levels from English/German tooltip text (longest alias first to avoid substring collisions)."""
    found: dict[str, int] = {}
    masked = text.lower()
    lvl_pattern = "|".join(sorted((re.escape(k) for k in LEVEL_TOKENS), key=len, reverse=True))
    # Sort all (alias, canon) pairs by alias length descending so 'blast protection' beats 'protection'
    alias_pairs = sorted(
        ((alias, canon) for canon, aliases in ENCHANT_ALIASES.items() for alias in aliases),
        key=lambda p: len(p[0]),
        reverse=True,
    )
    for alias, canon in alias_pairs:
        if canon in found:
            continue
        pattern = rf"(?<![a-z_]){re.escape(alias)}(?:\s+({lvl_pattern}))?(?![a-z0-9_])"
        m = re.search(pattern, masked)
        if m:
            lvl_tok = m.group(1)
            lvl = LEVEL_TOKENS.get(lvl_tok, 1) if lvl_tok else 1
            found[canon] = lvl
            # Blank out matched span so shorter aliases (e.g. 'protection') don't re-match inside 'blast protection'
            masked = masked[: m.start()] + (" " * (m.end() - m.start())) + masked[m.end() :]
    if found:
        return found

    # Fuzzy fallback for single-char OCR glitches (e.g. 'rortune' -> 'fortune', 'mend1ng' -> 'mending')
    alias_to_canon = {
        alias: canon
        for canon, aliases in ENCHANT_ALIASES.items()
        for alias in aliases
        if len(alias) >= 5
    }
    all_aliases = list(alias_to_canon.keys())
    for seg in re.split(r"[|\n]+", text.lower()):
        seg_clean = seg.strip()
        if not seg_clean or "enchanted" in seg_clean or "verzaubertes" in seg_clean:
            continue
        tokens = re.findall(r"[a-zäöüß0-9|]+", seg_clean)
        if not tokens:
            continue
        lvl = 1
        if len(tokens) >= 2 and tokens[-1] in LEVEL_TOKENS:
            lvl = LEVEL_TOKENS[tokens[-1]]
            phrase = " ".join(tokens[:-1])
        else:
            phrase = " ".join(tokens)
        matches = difflib.get_close_matches(phrase, all_aliases, n=1, cutoff=0.78)
        if matches:
            found[alias_to_canon[matches[0]]] = lvl
    return found


def matches_target(offer: ParsedOffer, rule: TargetRule, price_mode: str = "base") -> bool:
    price = offer.emerald_cost if price_mode == "base" else (offer.adjusted_cost if offer.adjusted_cost is not None else offer.emerald_cost)
    if rule.max_price is not None:
        if price is not None and price > rule.max_price:
            return False

    if rule.text_match:
        return bool(re.search(rule.text_match, offer.raw_text, re.IGNORECASE))

    if rule.enchant:
        enchants = offer.enchantments or {}
        lvl = enchants.get(rule.enchant)
        if lvl is None:
            return False
        if rule.min_level is not None and lvl < rule.min_level:
            return False
        if rule.max_price is not None and price is None:
            return False
        return True

    return False


def find_villager(client: HorizonClient, villager_id: int | None, radius: float = 8.0) -> dict[str, Any] | None:
    res = client.cmd(f"entities {radius} villager")
    entities = res.get("entities", [])
    if villager_id is not None:
        for e in entities:
            if e.get("id") == villager_id:
                return e
        return None
    candidates = [
        e for e in entities
        if not e.get("baby", False) and (e.get("villager") or {}).get("level", 1) <= 1
    ]
    if candidates:
        return candidates[0]
    adults = [e for e in entities if not e.get("baby", False)]
    return adults[0] if adults else None


def find_lectern(client: HorizonClient, radius: int = 6) -> tuple[int, int, int] | None:
    res = client.cmd(f"find-block lectern {radius}")
    nearest = res.get("nearest") or []
    if not nearest:
        return None
    first = nearest[0]
    pos = first.get("pos") if isinstance(first, dict) else first
    if isinstance(pos, list) and len(pos) == 3:
        return int(pos[0]), int(pos[1]), int(pos[2])
    return None


def find_best_axe_slot(inv: dict[str, Any], min_durability: int) -> tuple[int | None, str | None, int | None]:
    hotbar = inv.get("hotbar") or []
    for axe_id in AXE_PRIORITY:
        for entry in hotbar:
            if entry.get("item") == axe_id:
                dur = entry.get("durability_left")
                if dur is not None and dur < min_durability:
                    raise HorizonError(
                        f"Axe {axe_id} durability is low ({dur} < {min_durability}). Stopping to protect your tool!"
                    )
                return int(entry["slot"]), axe_id, dur
    return None, None, None


def _player_overlaps_block(pos: list[float], bx: int, bz: int, margin: float = 0.36) -> bool:
    px, pz = float(pos[0]), float(pos[2])
    return (bx - margin) <= px <= (bx + 1.0 + margin) and (bz - margin) <= pz <= (bz + 1.0 + margin)


def ensure_clear_of_block(
    client: HorizonClient,
    bx: int,
    by: int,
    bz: int,
    home_pos: list[float] | None,
) -> None:
    """Step back until the player's hitbox is completely outside the lectern cell (bx, by, bz)."""
    for _ in range(6):
        st = client.cmd("state")
        pos = (st.get("player") or {}).get("position")
        if not (isinstance(pos, list) and len(pos) == 3):
            return
        if not _player_overlaps_block(pos, bx, bz):
            return
        # Face the lectern cell center and walk backward cleanly out of it
        client.cmd(f"look-at {bx + 0.5:.2f} {by + 0.5:.2f} {bz + 0.5:.2f}")
        client.cmd("move back 0.25 --sneak")
        time.sleep(0.08)
    # Fallback: direct goto home_pos if still overlapping
    if home_pos is not None:
        try:
            client.cmd(f"goto {home_pos[0]:.2f} {home_pos[1]:.2f} {home_pos[2]:.2f} --near 0.2 --direct --timeout 3")
        except HorizonError:
            pass


def _dist_xz(a: list[float], b: list[float]) -> float:
    dx = float(a[0]) - float(b[0])
    dz = float(a[2]) - float(b[2])
    return (dx * dx + dz * dz) ** 0.5


def return_to_home(
    client: HorizonClient,
    home_pos: list[float] | None,
    home_yaw: float | None,
    home_pitch: float | None,
    lectern_pos: tuple[int, int, int] | None = None,
) -> None:
    """Return to the exact starting position and viewing direction (yaw, pitch)."""
    if home_pos is not None:
        hx, hy, hz = home_pos
        for _ in range(8):
            st = client.cmd("state")
            pos = (st.get("player") or {}).get("position")
            if not (isinstance(pos, list) and len(pos) == 3):
                break
            overlaps = lectern_pos is not None and _player_overlaps_block(pos, lectern_pos[0], lectern_pos[2])
            if _dist_xz(pos, home_pos) <= 0.22 and not overlaps:
                break
            # Face home_pos and sneak-step directly toward it (reliable even under low top slabs)
            dist = _dist_xz(pos, home_pos)
            step_s = min(0.35, max(0.10, dist / 1.3))
            client.cmd(f"look-at {hx:.3f} {hy + 1.2:.3f} {hz:.3f}")
            client.cmd(f"move forward {step_s:.2f} --sneak")
            time.sleep(0.06)

    if lectern_pos is not None:
        ensure_clear_of_block(client, lectern_pos[0], lectern_pos[1], lectern_pos[2], home_pos)

    if home_yaw is not None and home_pitch is not None:
        client.cmd(f"look {home_yaw:.3f} {home_pitch:.3f}")


def ensure_lectern_in_hotbar(
    client: HorizonClient,
    allow_collect: bool,
    lectern_pos: tuple[int, int, int] | None = None,
    home_pos: list[float] | None = None,
    home_yaw: float | None = None,
    home_pitch: float | None = None,
) -> int:
    moved_for_pickup = False
    for attempt in range(5):
        inv = client.cmd("inventory")
        for entry in inv.get("hotbar") or []:
            if entry.get("item") == "minecraft:lectern" and (entry.get("count") or 0) > 0:
                if moved_for_pickup:
                    return_to_home(client, home_pos, home_yaw, home_pitch, lectern_pos)
                return int(entry["slot"])

        main_slot = None
        for entry in inv.get("main") or []:
            if entry.get("item") == "minecraft:lectern" and (entry.get("count") or 0) > 0:
                main_slot = int(entry["slot"])
                break

        if main_slot is not None:
            empty_hotbar = None
            for entry in inv.get("hotbar") or []:
                if entry.get("item") is None:
                    empty_hotbar = int(entry["slot"])
                    break
            target_hotbar = empty_hotbar if empty_hotbar is not None else 8
            client.cmd("open-inventory")
            time.sleep(0.15)
            client.cmd(f"click-slot {main_slot}")
            time.sleep(0.08)
            client.cmd(f"click-slot {target_hotbar}")
            time.sleep(0.08)
            if empty_hotbar is None:
                client.cmd(f"click-slot {main_slot}")
                time.sleep(0.08)
            client.cmd("close")
            time.sleep(0.15)
            continue

        if attempt == 0:
            time.sleep(0.6)
        elif attempt in (1, 2, 3) and allow_collect:
            moved_for_pickup = True
            drops = client.cmd("entities 6 item").get("entities") or []
            lectern_drops = [
                d for d in drops if ((d.get("item") or {}).get("item") == "minecraft:lectern")
            ]
            target_pt = None
            if lectern_drops:
                target_pt = lectern_drops[0].get("pos")
            elif lectern_pos is not None:
                target_pt = [lectern_pos[0] + 0.5, float(lectern_pos[1]), lectern_pos[2] + 0.5]
            if isinstance(target_pt, list) and len(target_pt) == 3:
                print(
                    f"  Lectern dropped forward ({target_pt[0]:.1f}, {target_pt[1]:.1f}, {target_pt[2]:.1f}); sneaking forward to grab...",
                    flush=True,
                )
                client.cmd(f"look-at {target_pt[0]:.2f} {target_pt[1] + 0.3:.2f} {target_pt[2]:.2f}")
                client.cmd("move forward 0.35 --sneak")
                time.sleep(0.25)
                if attempt == 2:
                    client.cmd("move forward 0.35 --sneak")
                    time.sleep(0.25)

    if moved_for_pickup:
        return_to_home(client, home_pos, home_yaw, home_pitch, lectern_pos)
    raise HorizonError("No lectern found in inventory after breaking! Make sure you stand close to the lectern (or keep extra lecterns in your inventory).")


def check_safety(client: HorizonClient, last_seq: int, stop_on_pause: bool) -> int:
    ev = client.cmd(f"events --since {last_seq}")
    new_last = int(ev.get("last", last_seq))
    for item in ev.get("events") or []:
        kind = item.get("kind")
        if kind in ("hurt", "death"):
            raise HorizonError(f"Safety abort: detected `{kind}` event ({item})! Stopping AFK script.")

    st = client.cmd("state")
    screen = st.get("screen")
    if screen == "dead":
        raise HorizonError("Safety abort: player is dead!")
    if screen == "paused" or st.get("paused"):
        if stop_on_pause:
            raise HorizonError("Game is paused (--stop-on-pause). Stopping cleanly.")
        print("  Game is paused — waiting for you to resume (press Ctrl+C to quit)...")
        while True:
            time.sleep(0.5)
            st = client.cmd("state")
            if st.get("screen") != "paused" and not st.get("paused"):
                print("  Resumed!")
                break
    return new_last


def close_to_playing(client: HorizonClient) -> None:
    st = client.cmd("state")
    if st.get("screen") != "playing":
        client.cmd("close")
        for _ in range(20):
            time.sleep(0.05)
            if client.cmd("state").get("screen") == "playing":
                return


def read_slot_map(screen_data: dict[str, Any]) -> dict[int, dict[str, Any]]:
    slots = screen_data.get("slots") or []
    return {int(s["slot"]): s for s in slots if isinstance(s, dict) and "slot" in s}


def open_and_read_trades(
    client: HorizonClient,
    villager_id: int,
    ui_delay: float,
    ocr: WindowsOcrWorker | None,
    tmp_shot: str,
    debug_ui: bool,
) -> list[ParsedOffer]:
    """
    Open the villager's Merchant screen and inspect the Novice trade rows (rows 0 and 1).
    1. Clicks each trade row's result icon (hovering its tooltip AND selecting the offer).
    2. If slot-650 populates (player carries Emeralds + Book), reads exact JSON & emerald cost.
    3. Otherwise captures a screenshot and OCRs the hovered tooltip via Windows WinRT OCR.
    """
    close_to_playing(client)
    client.cmd(f"look-at entity {villager_id}")
    client.cmd("wait 2")
    client.cmd("mouse right click")
    deadline = time.time() + 1.8
    while time.time() < deadline:
        time.sleep(0.1)
        if client.cmd("state").get("screen") == "station":
            break

    time.sleep(ui_delay)
    ui_data = client.cmd("ui")
    if ui_data.get("screen") != "station":
        return []

    gui_w, gui_h = ui_data.get("gui_size") or [854.0, 480.0]
    gui_w = float(gui_w)
    gui_h = float(gui_h)
    # Standard Minecraft Merchant GUI is 276 x 166 centered in the GUI viewport.
    # Trade rows: leftPos + 5, topPos + 18 + 20*row (each 88 x 20).
    # Result icon inside each row is centered at leftPos + 81, topPos + 28 + 20*row.
    left_pos = (gui_w - 276.0) / 2.0
    top_pos = (gui_h - 166.0) / 2.0

    offers: list[ParsedOffer] = []
    # Novice librarians always have 2 trades (rows 0 and 1)
    for row in (0, 1):
        icon_x = left_pos + 81.0
        icon_y = top_pos + 28.0 + 20.0 * row
        client.cmd(f"click-at {icon_x:.1f} {icon_y:.1f}")
        time.sleep(0.12)

        scr = client.cmd("screen")
        smap = read_slot_map(scr)
        result_slot = smap.get(650) or {}
        cost_a_slot = smap.get(600) or {}
        cost_b_slot = smap.get(601) or {}

        if result_slot.get("item"):
            item = str(result_slot["item"])
            ench = parse_components_enchantments(result_slot.get("components"))
            slot_em_cost: int | None = None
            for cs in (cost_a_slot, cost_b_slot):
                if cs.get("item") == "minecraft:emerald" and isinstance(cs.get("count"), int):
                    slot_em_cost = int(cs["count"])
                    break
            # slot-600 holds the adjusted cost; read screenshot pixels too so we still know the true base price!
            base_cost = slot_em_cost
            adj_cost = slot_em_cost
            has_mod = False
            if ocr is not None and item in ("minecraft:enchanted_book", "minecraft:bookshelf"):
                client.cmd(f"screenshot {tmp_shot}")
                _, px_base, px_adj, px_mod = ocr.read_trade_row(tmp_shot, gui_w, gui_h, left_pos, top_pos, row)
                if px_base is not None:
                    base_cost = px_base
                    adj_cost = px_adj if px_adj is not None else slot_em_cost
                    has_mod = px_mod
            offers.append(
                ParsedOffer(
                    row=row,
                    raw_text=json.dumps(result_slot, ensure_ascii=False),
                    item=item,
                    enchantments=ench or None,
                    emerald_cost=base_cost,
                    adjusted_cost=adj_cost,
                    has_price_modifier=has_mod,
                    source="slot-650",
                )
            )
            continue

        # Fallback: tooltip OCR + pixel-exact Buy-A base & adjusted prices on hovered trade result icon
        if ocr is not None:
            client.cmd(f"screenshot {tmp_shot}")
            lines, base_c, adj_c, has_mod = ocr.read_trade_row(tmp_shot, gui_w, gui_h, left_pos, top_pos, row)
            text = " | ".join(lines)
            if debug_ui:
                print(f"  [DEBUG OCR row {row}] base={base_c} adj={adj_c} mod={has_mod} lines={lines}")
            ench = parse_text_for_enchantments(text)
            item_guess = None
            lowered = text.lower()
            if "enchanted book" in lowered or "verzaubertes buch" in lowered or ench:
                item_guess = "minecraft:enchanted_book"
            elif "emerald" in lowered or "smaragd" in lowered:
                item_guess = "minecraft:emerald"
            elif "bookshelf" in lowered or "bücherregal" in lowered:
                item_guess = "minecraft:bookshelf"

            # For Enchanted Book or Bookshelf trades, Buy-A is always Emeralds!
            is_em_buy = item_guess in ("minecraft:enchanted_book", "minecraft:bookshelf")
            em_base = base_c if is_em_buy else None
            em_adj = adj_c if is_em_buy else None

            if ench or item_guess or text:
                offers.append(
                    ParsedOffer(
                        row=row,
                        raw_text=text,
                        item=item_guess,
                        enchantments=ench or None,
                        emerald_cost=em_base,
                        adjusted_cost=em_adj,
                        has_price_modifier=has_mod if is_em_buy else False,
                        source="ocr",
                    )
                )

    return offers


def parse_target_spec(spec: str) -> TargetRule:
    """Parse 'enchant[:min_level[:max_price]]', e.g. 'mending:1:14' or 'unbreaking:3:20'."""
    parts = spec.split(":")
    enchant = normalize_enchant_id(parts[0])
    min_level = int(parts[1]) if len(parts) >= 2 and parts[1] else None
    max_price = int(parts[2]) if len(parts) >= 3 and parts[2] else None
    return TargetRule(enchant=enchant, min_level=min_level, max_price=max_price)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="AFK Librarian Villager reroller using Horizon's control socket (horizon-ctl)."
    )
    p.add_argument("--control-file", help="Path to horizon-control.json or Unix socket (auto-detected by default).")
    p.add_argument("--enchant", help="Target enchantment name (e.g. mending, unbreaking, efficiency, reparatur).")
    p.add_argument("--level", type=int, help="Minimum enchantment level (e.g. 3 for Unbreaking III).")
    p.add_argument("--max-price", type=int, help="Maximum emerald price allowed (checked against actual base price by default).")
    p.add_argument(
        "--price-mode",
        choices=("base", "adjusted"),
        default="base",
        help="Whether --max-price checks the actual unmodified base price ('base', default) or the discounted/penalized price ('adjusted').",
    )
    p.add_argument(
        "--target",
        action="append",
        default=[],
        help="Repeatable target spec 'enchant[:min_level[:max_price]]', e.g. --target mending:1:14 --target unbreaking:3:20",
    )
    p.add_argument("--match", help="Case-insensitive regex/substring match against raw trade text/tooltip.")
    p.add_argument("--lectern", nargs=3, type=int, metavar=("X", "Y", "Z"), help="Lectern block coordinates (auto-detected if omitted).")
    p.add_argument("--villager", type=int, help="Villager entity ID (auto-detected nearest adult unlocked villager if omitted).")
    p.add_argument("--sneak", action="store_true", help="Sneak when placing the lectern.")
    p.add_argument("--no-collect", action="store_true", help="Do not run `collect` if a broken lectern is out of pickup range.")
    p.add_argument("--min-durability", type=int, default=25, help="Stop before axe durability falls below this value (default: 25).")
    p.add_argument("--ui-delay", type=float, default=0.25, help="Seconds to wait after opening trade menu (default: 0.25).")
    p.add_argument("--max-attempts", type=int, default=0, help="Maximum reroll cycles (0 = unlimited).")
    p.add_argument("--close-on-match", action="store_true", help="Close the trade UI after finding a match (default: leave it open).")
    p.add_argument("--stop-on-pause", action="store_true", help="Exit if you open the pause menu instead of waiting.")
    p.add_argument("--inspect", action="store_true", help="Dry-run: open nearest villager, read trades, and exit.")
    p.add_argument("--debug-ui", action="store_true", help="Print raw OCR lines on every roll.")
    return p


def main() -> int:
    args = build_arg_parser().parse_args()

    rules: list[TargetRule] = []
    for spec in args.target:
        rules.append(parse_target_spec(spec))
    if args.enchant:
        rules.append(
            TargetRule(
                enchant=normalize_enchant_id(args.enchant),
                min_level=args.level,
                max_price=args.max_price,
            )
        )
    if args.match:
        rules.append(TargetRule(text_match=args.match, max_price=args.max_price))

    if not args.inspect and not rules:
        print("Error: specify at least one target (--enchant, --target, or --match), or use --inspect.", file=sys.stderr)
        return 2

    client = HorizonClient(control_path=args.control_file)
    ocr: WindowsOcrWorker | None = WindowsOcrWorker() if os.name == "nt" else None
    tmp_shot = os.path.join(tempfile.gettempdir(), "horizon-librarian-tooltip.png")

    try:
        client.connect()
        hello = client.cmd("hello")
        print(f"Connected to Horizon {hello.get('release')} (protocol {hello.get('protocol')})")

        if args.inspect:
            v = find_villager(client, args.villager, radius=8.0)
            if not v:
                print("No villager found within 8 blocks. Stand closer to a villager and retry.")
                return 1
            print(f"Inspecting villager #{v['id']} ({v.get('villager')}) at distance {v.get('distance', 0):.1f}...")
            offers = open_and_read_trades(client, int(v["id"]), args.ui_delay, ocr, tmp_shot, debug_ui=True)
            close_to_playing(client)
            print(f"\nParsed {len(offers)} offer(s):")
            for o in offers:
                print(
                    f"  - [row {o.row}, {o.source}] {o.summary()}  "
                    f"[ench={o.enchantments}, base_em={o.emerald_cost}, adj_em={o.adjusted_cost}, mod={o.has_price_modifier}]"
                )
            return 0

        # Resolve lectern coordinates
        if args.lectern:
            lx, ly, lz = args.lectern
        else:
            found_l = find_lectern(client, radius=6)
            if not found_l:
                print(
                    "Error: no lectern found within 6 blocks. Place the lectern once in front of the villager "
                    "(or pass --lectern X Y Z).",
                    file=sys.stderr,
                )
                return 1
            lx, ly, lz = found_l

        # Resolve villager
        villager = find_villager(client, args.villager, radius=8.0)
        if not villager:
            print("Error: no adult villager found within 8 blocks.", file=sys.stderr)
            return 1
        vid = int(villager["id"])
        vinfo = villager.get("villager") or {}
        if int(vinfo.get("level", 1)) > 1:
            print(
                f"Error: villager #{vid} is already level {vinfo.get('level')} (trades are locked and cannot be rerolled).",
                file=sys.stderr,
            )
            return 1

        # Note: both slot-650 (when carrying emeralds+book) and Buy-A pixel count support --max-price!

        ev_init = client.cmd("events")
        last_seq = int(ev_init.get("last", 0))
        st_init = client.cmd("state")
        pl_init = st_init.get("player") or {}
        p_init = pl_init.get("position")
        home_pos = [float(p_init[0]), float(p_init[1]), float(p_init[2])] if isinstance(p_init, list) and len(p_init) == 3 else None
        home_yaw = float(pl_init["yaw"]) if isinstance(pl_init.get("yaw"), (int, float)) else None
        home_pitch = float(pl_init["pitch"]) if isinstance(pl_init.get("pitch"), (int, float)) else None

        print(f"Target villager: #{vid} (profession={vinfo.get('profession')}, distance={villager.get('distance', 0):.1f})")
        print(f"Lectern position: ({lx}, {ly}, {lz})")
        print("Looking for: " + " OR ".join(r.describe() for r in rules) + f" (price mode: {args.price_mode})")
        print("Press Ctrl+C in this terminal at any time to stop.\n", flush=True)

        attempt = 0
        while args.max_attempts == 0 or attempt < args.max_attempts:
            last_seq = check_safety(client, last_seq, args.stop_on_pause)

            villager = None
            for _ in range(10):
                villager = find_villager(client, vid, radius=12.0)
                if villager:
                    break
                time.sleep(0.25)
            if not villager:
                raise HorizonError(f"Lost sight of villager #{vid} within 12 blocks.")
            vinfo = villager.get("villager") or {}
            if int(vinfo.get("level", 1)) > 1:
                raise HorizonError(f"Villager #{vid} reached level {vinfo.get('level')} (locked). Stopping.")
            prof = str(vinfo.get("profession", "none"))

            if prof == "librarian":
                attempt += 1
                offers = open_and_read_trades(client, vid, args.ui_delay, ocr, tmp_shot, args.debug_ui)
                summary = " | ".join(o.summary() for o in offers) if offers else "(no trades detected)"
                print(f"[#{attempt}] {summary}", flush=True)

                for offer in offers:
                    for rule in rules:
                        if matches_target(offer, rule, price_mode=args.price_mode):
                            print("\n" + "=" * 60)
                            print(f"MATCH FOUND on roll #{attempt}!")
                            print(f"  Rule:  {rule.describe()} ({args.price_mode} price)")
                            print(f"  Trade: {offer.summary()}")
                            print("=" * 60, flush=True)
                            if args.close_on_match:
                                close_to_playing(client)
                            beep_alert()
                            return 0

                close_to_playing(client)

            # Step 1: Break lectern if present
            blk = client.cmd(f"block {lx} {ly} {lz}")
            blk_name = str(blk.get("block") or blk.get("state") or "")
            if "lectern" in blk_name:
                inv = client.cmd("inventory")
                axe_slot, _, _ = find_best_axe_slot(inv, args.min_durability)
                if axe_slot is not None:
                    client.cmd(f"select {axe_slot + 1}")
                client.cmd(f"break {lx} {ly} {lz} --timeout 10")

                drop_start = time.time()
                warned_drop = False
                while True:
                    last_seq = check_safety(client, last_seq, args.stop_on_pause)
                    v_now = find_villager(client, vid, radius=10.0)
                    if v_now and (v_now.get("villager") or {}).get("profession") == "none":
                        break
                    elapsed = time.time() - drop_start
                    if elapsed > 6.0 and not warned_drop:
                        st = client.cmd("state")
                        tod = (st.get("time") or {}).get("time_of_day") if isinstance(st.get("time"), dict) else st.get("time")
                        print(
                            f"  Waiting for villager #{vid} to drop profession (time_of_day={tod}). "
                            "Villagers only change jobs during daytime work hours (ticks 2000–9000).",
                            flush=True,
                        )
                        warned_drop = True
                    time.sleep(0.25)

            # Step 2: Place lectern back (making sure we're clear of the lectern cell first)
            lectern_slot = ensure_lectern_in_hotbar(
                client,
                allow_collect=not args.no_collect,
                lectern_pos=(lx, ly, lz),
                home_pos=home_pos,
                home_yaw=home_yaw,
                home_pitch=home_pitch,
            )
            ensure_clear_of_block(client, lx, ly, lz, home_pos)
            client.cmd(f"select {lectern_slot + 1}")
            sneak_flag = " --sneak" if args.sneak else ""
            try:
                client.cmd(f"place {lx} {ly} {lz}{sneak_flag}")
            except HorizonError as exc:
                print(f"  Place failed ({exc}), stepping back and retrying...", flush=True)
                return_to_home(client, home_pos, home_yaw, home_pitch, (lx, ly, lz))
                time.sleep(0.3)
                client.cmd(f"place {lx} {ly} {lz}{sneak_flag}")
            if home_yaw is not None and home_pitch is not None:
                client.cmd(f"look {home_yaw:.3f} {home_pitch:.3f}")

            # Step 3: Wait for villager to claim lectern and become librarian
            claim_start = time.time()
            warned_work_hours = False
            missing_ticks = 0
            while True:
                last_seq = check_safety(client, last_seq, args.stop_on_pause)
                v_now = find_villager(client, vid, radius=12.0)
                if not v_now:
                    missing_ticks += 1
                    if missing_ticks >= 20:
                        raise HorizonError(f"Villager #{vid} disappeared while waiting for lectern claim.")
                    time.sleep(0.25)
                    continue
                missing_ticks = 0
                cur_prof = (v_now.get("villager") or {}).get("profession")
                if cur_prof == "librarian":
                    break
                elapsed = time.time() - claim_start
                if elapsed > 8.0 and not warned_work_hours:
                    st = client.cmd("state")
                    tod = (st.get("time") or {}).get("time_of_day") if isinstance(st.get("time"), dict) else st.get("time")
                    print(
                        f"  Still waiting for villager #{vid} to become librarian "
                        f"(current={cur_prof}, time_of_day={tod}). "
                        "Villagers only claim jobs during work hours (~2000–9000) and if no other villager stole the lectern.",
                        flush=True,
                    )
                    warned_work_hours = True
                time.sleep(0.25)

        print(f"Reached --max-attempts ({args.max_attempts}) without finding a match.")
        return 1

    except KeyboardInterrupt:
        print("\nStopped by user (Ctrl+C).")
        try:
            close_to_playing(client)
        except Exception:
            pass
        return 130
    except HorizonError as exc:
        print(f"\nStopped: {exc}", file=sys.stderr)
        return 1
    finally:
        if ocr is not None:
            ocr.close()
        client.close()
        try:
            if os.path.exists(tmp_shot):
                os.remove(tmp_shot)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
