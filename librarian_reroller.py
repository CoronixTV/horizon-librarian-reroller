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

    # Remote-controllable via in-game /msg whispers from trusted accounts:
    python3.15 librarian_reroller.py --msg-control --allow-sender CoronixTV --idle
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
from dataclasses import dataclass, field
from typing import Any

# Canonical enchantment ID -> common aliases (English + German, used for both CLI and OCR)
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
    "lunge": ["lunge", "ausfall"],
    "wind_burst": ["wind burst", "wind_burst", "windstoß", "windstoss"],
    "curse_of_binding": ["curse of binding", "binding_curse", "curse_of_binding", "fluch der bindung"],
    "curse_of_vanishing": ["curse of vanishing", "vanishing_curse", "curse_of_vanishing", "fluch des verschwindens"],
}

# Extra chat/CLI shorthands (not used in OCR matching to avoid false positives)
CHAT_SHORTHAND_ALIASES: dict[str, str] = {
    "mend": "mending",
    "unb": "unbreaking",
    "effi": "efficiency",
    "eff": "efficiency",
    "fort": "fortune",
    "silk": "silk_touch",
    "sharp": "sharpness",
    "bane": "bane_of_arthropods",
    "boa": "bane_of_arthropods",
    "kb": "knockback",
    "fa": "fire_aspect",
    "loot": "looting",
    "sweeping": "sweeping_edge",
    "prot": "protection",
    "fp": "fire_protection",
    "fire_prot": "fire_protection",
    "fireprot": "fire_protection",
    "ff": "feather_falling",
    "feather": "feather_falling",
    "bp": "blast_protection",
    "blast_prot": "blast_protection",
    "blastprot": "blast_protection",
    "pp": "projectile_protection",
    "proj_prot": "projectile_protection",
    "projprot": "projectile_protection",
    "resp": "respiration",
    "aqua": "aqua_affinity",
    "depth": "depth_strider",
    "frost": "frost_walker",
    "inf": "infinity",
    "lots": "luck_of_the_sea",
    "qc": "quick_charge",
    "binding": "curse_of_binding",
    "vanishing": "curse_of_vanishing",
}

ENCHANT_MAX_LEVEL: dict[str, int] = {
    "mending": 1, "unbreaking": 3, "efficiency": 5, "fortune": 3, "silk_touch": 1,
    "sharpness": 5, "smite": 5, "bane_of_arthropods": 5, "knockback": 2,
    "fire_aspect": 2, "looting": 3, "sweeping_edge": 3, "protection": 4,
    "fire_protection": 4, "feather_falling": 4, "blast_protection": 4,
    "projectile_protection": 4, "respiration": 3, "aqua_affinity": 1,
    "thorns": 3, "depth_strider": 3, "frost_walker": 2, "power": 5,
    "punch": 2, "flame": 1, "infinity": 1, "luck_of_the_sea": 3, "lure": 3,
    "loyalty": 3, "impaling": 5, "riptide": 3, "channeling": 1, "multishot": 1,
    "quick_charge": 3, "piercing": 4, "density": 5, "breach": 4, "lunge": 3,
    "wind_burst": 3, "curse_of_binding": 1, "curse_of_vanishing": 1,
}

TREASURE_ENCHANTS: set[str] = {
    "mending", "frost_walker", "curse_of_binding", "curse_of_vanishing",
}


def cheapest_base_price(enchant: str, level: int) -> int:
    """Return Minecraft Java Edition's lowest possible unmodified librarian emerald price."""
    base = 2 + 3 * max(1, level)
    return min(64, base * 2 if enchant in TREASURE_ENCHANTS else base)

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
    """Normalize an enchantment name/alias/shorthand to its bare canonical id (e.g. 'mending')."""
    cleaned = name.strip().lower().removeprefix("minecraft:").replace("-", "_").replace(" ", "_")
    if cleaned in ENCHANT_ALIASES:
        return cleaned
    if cleaned in CHAT_SHORTHAND_ALIASES:
        return CHAT_SHORTHAND_ALIASES[cleaned]
    space_form = name.strip().lower().removeprefix("minecraft:")
    if space_form in CHAT_SHORTHAND_ALIASES:
        return CHAT_SHORTHAND_ALIASES[space_form]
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

    def __init__(self, control_path: str | None = None, timeout: float = 35.0, keep_sneak: bool = True):
        self.control_path = control_path or self._default_control_path()
        self.timeout = timeout
        self.keep_sneak = keep_sneak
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
        ensure_sneaking(client)
        time.sleep(0.08)
    # Fallback: direct goto home_pos if still overlapping
    if home_pos is not None:
        try:
            client.cmd(f"goto {home_pos[0]:.2f} {home_pos[1]:.2f} {home_pos[2]:.2f} --near 0.2 --direct --timeout 3")
        except HorizonError:
            pass
    ensure_sneaking(client)


def ensure_sneaking(client: HorizonClient) -> None:
    """Keep the sneak (shift) key held down whenever client.keep_sneak is enabled."""
    if not client.keep_sneak:
        return
    try:
        client.cmd("key shift down")
    except HorizonError:
        pass


def release_sneak(client: HorizonClient) -> None:
    """Release the sneak (shift) key cleanly."""
    try:
        client.cmd("key shift up")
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
            ensure_sneaking(client)
            time.sleep(0.06)

    if lectern_pos is not None:
        ensure_clear_of_block(client, lectern_pos[0], lectern_pos[1], lectern_pos[2], home_pos)

    if home_yaw is not None and home_pitch is not None:
        client.cmd(f"look {home_yaw:.3f} {home_pitch:.3f}")
    ensure_sneaking(client)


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
            ensure_sneaking(client)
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
                ensure_sneaking(client)
                time.sleep(0.25)
                if attempt == 2:
                    client.cmd("move forward 0.35 --sneak")
                    ensure_sneaking(client)
                    time.sleep(0.25)

    if moved_for_pickup:
        return_to_home(client, home_pos, home_yaw, home_pitch, lectern_pos)
    raise HorizonError("No lectern found in inventory after breaking! Make sure you stand close to the lectern (or keep extra lecterns in your inventory).")


def check_safety(client: HorizonClient, last_seq: int, stop_on_pause: bool) -> tuple[int, int]:
    """Check hurt/death events and pause state. Returns (new_last_seq, new_chat_event_count)."""
    ev = client.cmd(f"events --since {last_seq}")
    new_last = int(ev.get("last", last_seq))
    new_chat_events = 0
    for item in ev.get("events") or []:
        kind = item.get("event") or item.get("kind")
        if kind in ("hurt", "death"):
            raise HorizonError(f"Safety abort: detected `{kind}` event ({item})! Stopping AFK script.")
        if kind == "chat":
            new_chat_events += 1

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
                ensure_sneaking(client)
                break
    return new_last, new_chat_events


def close_to_playing(client: HorizonClient) -> None:
    st = client.cmd("state")
    if st.get("screen") != "playing":
        client.cmd("close")
        for _ in range(20):
            time.sleep(0.05)
            if client.cmd("state").get("screen") == "playing":
                ensure_sneaking(client)
                return
    ensure_sneaking(client)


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


ROMAN_EXACT: dict[str, int] = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5}
MIN_KEYWORDS: set[str] = {"min", "cheapest", "lowest", "billig", "guenstig", "günstig"}


def _parse_level_token(tok: str) -> int | None:
    t = tok.strip().lower()
    if t.isdigit():
        return int(t)
    return ROMAN_EXACT.get(t)


def parse_target_spec(spec: str, strict_enchant: bool = False) -> TargetRule:
    """
    Parse a target rule in either colon or space-separated form:
      - 'mending:1:10', 'unbreaking:3:11', 'sharpness:5:min', 'sharpness:min'
      - 'mending min', 'mending 12', 'sharpness 5 17', 'fire aspect 2 min', 'effi min'
    """
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty target specification.")

    if ":" in raw:
        parts = [p.strip() for p in raw.split(":")]
        enchant = normalize_enchant_id(parts[0])
        if strict_enchant and enchant not in ENCHANT_ALIASES:
            raise ValueError(f"Unknown enchantment '{parts[0]}'.")
        min_level: int | None = None
        max_price: int | None = None
        if len(parts) == 2 and parts[1]:
            if parts[1].lower() in MIN_KEYWORDS:
                min_level = ENCHANT_MAX_LEVEL.get(enchant, 1)
                max_price = cheapest_base_price(enchant, min_level)
            else:
                lvl = _parse_level_token(parts[1])
                if lvl is None:
                    raise ValueError(f"Invalid level '{parts[1]}' in '{spec}'.")
                min_level = lvl
        elif len(parts) >= 3:
            if parts[1]:
                if parts[1].lower() == "max":
                    min_level = ENCHANT_MAX_LEVEL.get(enchant, 1)
                else:
                    lvl = _parse_level_token(parts[1])
                    if lvl is None:
                        raise ValueError(f"Invalid level '{parts[1]}' in '{spec}'.")
                    min_level = lvl
            if parts[2]:
                if parts[2].lower() in MIN_KEYWORDS:
                    eff_lvl = min_level if min_level is not None else ENCHANT_MAX_LEVEL.get(enchant, 1)
                    if min_level is None:
                        min_level = eff_lvl
                    max_price = cheapest_base_price(enchant, eff_lvl)
                elif parts[2].isdigit():
                    max_price = int(parts[2])
                else:
                    raise ValueError(f"Invalid max price '{parts[2]}' in '{spec}'.")
        return TargetRule(enchant=enchant, min_level=min_level, max_price=max_price)

    tokens = raw.split()
    tail_price: int | None = None
    tail_min_price = False
    tail_level: int | None = None

    # Peel optional price ('min' or number) and optional level from the right
    if len(tokens) >= 2 and tokens[-1].lower() in MIN_KEYWORDS:
        tail_min_price = True
        tokens.pop()
        if len(tokens) >= 2:
            maybe_lvl = _parse_level_token(tokens[-1])
            if maybe_lvl is not None:
                tail_level = maybe_lvl
                tokens.pop()
    elif len(tokens) >= 3 and tokens[-1].isdigit() and _parse_level_token(tokens[-2]) is not None:
        tail_price = int(tokens.pop())
        tail_level = _parse_level_token(tokens.pop())
    elif len(tokens) >= 2 and (tokens[-1].isdigit() or tokens[-1].lower() in ROMAN_EXACT):
        num = _parse_level_token(tokens[-1])
        candidate_enchant = normalize_enchant_id(" ".join(tokens[:-1]))
        max_lvl = ENCHANT_MAX_LEVEL.get(candidate_enchant, 5)
        if num is not None:
            tokens.pop()
            if max_lvl == 1 and num > 1:
                tail_level = 1
                tail_price = num
            elif num > max_lvl:
                tail_level = max_lvl
                tail_price = num
            else:
                tail_level = num

    enchant_raw = " ".join(tokens)
    enchant = normalize_enchant_id(enchant_raw)
    if strict_enchant and enchant not in ENCHANT_ALIASES:
        raise ValueError(f"Unknown enchantment '{enchant_raw}'.")

    if tail_min_price:
        if tail_level is None:
            tail_level = ENCHANT_MAX_LEVEL.get(enchant, 1)
        tail_price = cheapest_base_price(enchant, tail_level)

    return TargetRule(enchant=enchant, min_level=tail_level, max_price=tail_price)


# ---------------------------------------------------------------------------
# In-game /msg whisper remote control
# ---------------------------------------------------------------------------

WHISPER_FALLBACK_PATTERNS = [
    re.compile(r"^([A-Za-z0-9_]{1,16}) whispers to you: (.+)$"),
    re.compile(r"^([A-Za-z0-9_]{1,16}) flüstert dir zu: (.+)$"),
    re.compile(r"^\[(?:[^\]]*?\s)?([A-Za-z0-9_]{1,16})\s*->\s*(?:me|mir|you|dir)\]\s*(.+)$", re.IGNORECASE),
    re.compile(r"^From ([A-Za-z0-9_]{1,16}): (.+)$"),
]


def extract_text_from_component(comp: Any) -> str:
    """Recursively flatten a Minecraft JSON chat component into plain text."""
    if comp is None:
        return ""
    if isinstance(comp, str):
        return comp
    if isinstance(comp, list):
        return "".join(extract_text_from_component(x) for x in comp)
    if isinstance(comp, dict):
        parts: list[str] = []
        if "text" in comp and isinstance(comp["text"], str):
            parts.append(comp["text"])
        if "extra" in comp:
            parts.append(extract_text_from_component(comp["extra"]))
        if not parts and "with" in comp:
            parts.append(" ".join(extract_text_from_component(w) for w in comp["with"]))
        return "".join(parts)
    return str(comp)


def parse_whisper(plain: str, styled: Any) -> tuple[str, str] | None:
    """
    Extract (sender, body) from an incoming Minecraft /msg whisper.
    Uses the structured `styled` translation key first so public chat cannot spoof whispers.
    """
    if isinstance(styled, dict):
        tr = styled.get("translate")
        if tr == "commands.message.display.incoming":
            w = styled.get("with")
            if isinstance(w, list) and len(w) >= 2:
                sender = extract_text_from_component(w[0]).strip()
                body = extract_text_from_component(w[1]).strip()
                if sender and body:
                    return sender, body
            return None
        if tr in ("chat.type.text", "chat.type.emote", "commands.message.display.outgoing"):
            return None

    clean = plain.strip()
    if clean.startswith("<"):
        return None
    for pat in WHISPER_FALLBACK_PATTERNS:
        m = pat.match(clean)
        if m:
            return m.group(1).strip(), m.group(2).strip()
    return None


def send_whisper(client: HorizonClient, recipient: str, text: str, reply_cmd: str = "/minecraft:msg") -> None:
    """Send a whisper back to a Minecraft player (auto-chunked for MC chat length limit)."""
    safe_user = re.sub(r"[^A-Za-z0-9_]", "", recipient)
    if not safe_user:
        return
    clean_text = re.sub(r"[\r\n]+", " | ", text).strip()
    if not clean_text:
        return
    cmd_prefix = reply_cmd.strip() or "/minecraft:msg"
    if not cmd_prefix.startswith("/"):
        cmd_prefix = "/" + cmd_prefix

    max_len = 190
    chunks: list[str] = []
    remaining = clean_text
    while len(remaining) > max_len:
        cut = remaining.rfind(" | ", 0, max_len)
        if cut < 40:
            cut = remaining.rfind(" ", 0, max_len)
        if cut < 40:
            cut = max_len
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].lstrip(" |")
    if remaining:
        chunks.append(remaining)

    for idx, chunk in enumerate(chunks):
        try:
            client.cmd(f"chat {cmd_prefix} {safe_user} {chunk}")
        except HorizonError as exc:
            if "screen" in str(exc).lower():
                try:
                    close_to_playing(client)
                    client.cmd(f"chat {cmd_prefix} {safe_user} {chunk}")
                except HorizonError as exc2:
                    print(f"  [MSG] Failed to whisper {safe_user}: {exc2}", flush=True)
                    break
            else:
                print(f"  [MSG] Failed to whisper {safe_user}: {exc}", flush=True)
                break
        if idx + 1 < len(chunks):
            time.sleep(0.18)


def _format_inventory_read_mode(client: HorizonClient) -> str:
    try:
        inv = client.cmd("inventory")
        counts = inv.get("counts") or {}
        em = int(counts.get("minecraft:emerald", 0))
        books = int(counts.get("minecraft:book", 0))
        if em > 0 and books > 0:
            return f"exact slot-650 ({em} em, {books} books)"
        return f"OCR fallback! ({em} em, {books} books - carry emeralds+book for exact IV/V)"
    except Exception:
        return "unknown"


class MsgController:
    """Polls Horizon's chat buffer for authorized /msg whispers without replaying history."""

    def __init__(self, allowed_senders: list[str]) -> None:
        self.allowed_raw = [s.strip() for s in allowed_senders if s.strip()]
        self.allowed_lower = {s.lower() for s in self.allowed_raw}
        self.allow_all = "*" in self.allowed_lower
        self.prev_chat: list[str] = []
        self.last_sender: str | None = None
        self.known_senders: dict[str, str] = {}  # lower -> original casing

    def is_allowed(self, sender: str) -> bool:
        return self.allow_all or sender.lower() in self.allowed_lower

    def sync_baseline(self, client: HorizonClient) -> None:
        res = client.cmd("messages 20")
        self.prev_chat = [str(x) for x in (res.get("chat") or [])]

    def poll(self, client: HorizonClient, new_chat_hint: int = 0) -> list[tuple[str, str]]:
        res = client.cmd("messages 20")
        curr_chat = [str(x) for x in (res.get("chat") or [])]
        curr_styled = res.get("styled") or []

        shift = len(curr_chat)
        for k in range(len(curr_chat) + 1):
            rem = len(curr_chat) - k
            if rem <= len(self.prev_chat) and curr_chat[k:] == self.prev_chat[:rem]:
                shift = k
                break
        if shift == 0 and new_chat_hint > 0:
            shift = min(new_chat_hint, len(curr_chat))

        self.prev_chat = curr_chat
        if shift <= 0:
            return []

        commands: list[tuple[str, str]] = []
        # Process oldest -> newest
        for i in range(shift - 1, -1, -1):
            plain = curr_chat[i]
            styled = curr_styled[i] if i < len(curr_styled) else None
            parsed = parse_whisper(plain, styled)
            if not parsed:
                continue
            sender, body = parsed
            if not self.is_allowed(sender):
                print(f"  [MSG] Ignored whisper from unauthorized account '{sender}': {body}", flush=True)
                continue
            self.last_sender = sender
            self.known_senders[sender.lower()] = sender
            commands.append((sender, body))
        return commands

    def notify(self, client: HorizonClient, text: str) -> None:
        recipients: list[str] = []
        if self.last_sender:
            recipients.append(self.last_sender)
        for s in self.known_senders.values():
            if s.lower() not in {r.lower() for r in recipients}:
                recipients.append(s)
        if not recipients:
            for s in self.allowed_raw:
                if s != "*":
                    recipients.append(s)
        for r in recipients:
            send_whisper(client, r, text)


@dataclass
class RerollSession:
    rules: list[TargetRule]
    price_mode: str = "base"
    running: bool = True
    quit_requested: bool = False
    lectern_pos: tuple[int, int, int] | None = None
    lectern_pinned: bool = False
    villager_id: int | None = None
    villager_pinned: bool = False
    home_pos: list[float] | None = None
    home_yaw: float | None = None
    home_pitch: float | None = None
    attempt: int = 0
    last_seq: int = 0
    # Set whenever a /msg command mutates state in a way that should restart the current cycle
    interrupted: bool = False

    def capture_home(self, client: HorizonClient) -> None:
        st = client.cmd("state")
        pl = st.get("player") or {}
        p = pl.get("position")
        if isinstance(p, list) and len(p) == 3:
            self.home_pos = [float(p[0]), float(p[1]), float(p[2])]
        if isinstance(pl.get("yaw"), (int, float)):
            self.home_yaw = float(pl["yaw"])
        if isinstance(pl.get("pitch"), (int, float)):
            self.home_pitch = float(pl["pitch"])

    def resolve_station(self, client: HorizonClient) -> tuple[tuple[int, int, int], dict[str, Any]]:
        """Ensure lectern_pos and an unlocked villager are resolved before rolling."""
        if self.lectern_pos is None:
            found_l = find_lectern(client, radius=6)
            if not found_l:
                raise HorizonError(
                    "No lectern found within 6 blocks. Place a lectern or use 'lectern X Y Z'."
                )
            self.lectern_pos = found_l

        v = find_villager(client, self.villager_id if self.villager_pinned else None, radius=8.0)
        if not v:
            raise HorizonError("No adult villager found within 8 blocks.")
        vid = int(v["id"])
        vinfo = v.get("villager") or {}
        if int(vinfo.get("level", 1)) > 1:
            raise HorizonError(f"Villager #{vid} is already level {vinfo.get('level')} (locked).")
        self.villager_id = vid
        return self.lectern_pos, v

    def describe_rules(self) -> str:
        if not self.rules:
            return "(none)"
        return " OR ".join(r.describe() for r in self.rules)


def _find_player_entity(client: HorizonClient, player_name: str, radius: float = 64.0) -> dict[str, Any] | None:
    res = client.cmd(f"entities {radius} player")
    target_lower = player_name.strip().lower()
    for e in res.get("entities") or []:
        for key in ("name", "player", "custom_name", "username"):
            val = e.get(key)
            if isinstance(val, str) and val.strip().lower() == target_lower:
                return e
    return None


def _split_goal_specs(arg_str: str) -> list[str]:
    return [chunk.strip() for chunk in re.split(r"[,;]+", arg_str) if chunk.strip()]


def handle_msg_command(
    client: HorizonClient,
    session: RerollSession,
    msg_ctrl: MsgController,
    sender: str,
    raw_body: str,
    ocr: WindowsOcrWorker | None,
    tmp_shot: str,
    args: argparse.Namespace,
) -> None:
    body = raw_body.strip()
    if body.startswith("!"):
        body = body[1:].strip()
    if not body:
        return

    print(f"  [MSG] <{sender}> {body}", flush=True)
    parts = body.split()
    cmd = parts[0].lower()
    rest = body[len(parts[0]):].strip()

    # Normalize two-word 'goal <subcmd>' -> '<subcmd>'
    if cmd in ("goal", "goals", "target", "targets"):
        if not rest:
            send_whisper(client, sender, f"Goals ({session.price_mode}): {session.describe_rules()}")
            return
        sub_parts = rest.split()
        sub = sub_parts[0].lower()
        sub_rest = rest[len(sub_parts[0]):].strip()
        if sub in ("list", "show"):
            send_whisper(client, sender, f"Goals ({session.price_mode}): {session.describe_rules()}")
            return
        if sub in ("add", "set", "remove", "rm", "del", "clear"):
            cmd = sub
            rest = sub_rest
        else:
            # Treat 'goal mending min' as 'add mending min'
            cmd = "add"

    def reply(msg: str) -> None:
        print(f"  [MSG -> {sender}] {msg}", flush=True)
        send_whisper(client, sender, msg)

    try:
        if cmd == "help":
            reply(
                "Commands: start | stop | status | inspect | quit | "
                "goals | add <spec,...> | set <spec,...> | remove <ench> | clear | "
                "pricemode base|adjusted | pos <x y z> [direct] | come | goto <player> | "
                "here | lectern <x y z|auto> | villager <id|auto> | look <yaw pitch> | sneak on|off"
            )
            return

        if cmd == "status":
            state_lbl = "RUNNING" if session.running else "IDLE"
            pos_str = (
                f"({session.home_pos[0]:.1f}, {session.home_pos[1]:.1f}, {session.home_pos[2]:.1f})"
                if session.home_pos
                else "unset"
            )
            l_str = f"{session.lectern_pos}" if session.lectern_pos else "auto"
            v_str = f"#{session.villager_id}" if session.villager_id else "auto"
            inv_mode = _format_inventory_read_mode(client)
            reply(
                f"[{state_lbl}] rolls={session.attempt} | pos={pos_str} | "
                f"villager={v_str} | lectern={l_str} | read={inv_mode} | "
                f"goals ({session.price_mode}): {session.describe_rules()}"
            )
            return

        if cmd in ("list",):
            reply(f"Goals ({session.price_mode}): {session.describe_rules()}")
            return

        if cmd in ("stop", "pause"):
            was_running = session.running
            session.running = False
            session.interrupted = True
            try:
                close_to_playing(client)
            except Exception:
                pass
            reply("Stopped rerolling (now IDLE)." if was_running else "Already IDLE.")
            return

        if cmd in ("quit", "exit", "shutdown"):
            session.running = False
            session.quit_requested = True
            session.interrupted = True
            try:
                close_to_playing(client)
            except Exception:
                pass
            reply("Shutting down reroller script. Bye!")
            return

        if cmd in ("start", "resume", "go"):
            if not session.rules:
                reply("Cannot start: no goals set. Example: add mending min")
                return
            close_to_playing(client)
            if session.home_pos is None:
                session.capture_home(client)
            lpos, v = session.resolve_station(client)
            session.running = True
            session.interrupted = True
            inv_mode = _format_inventory_read_mode(client)
            reply(
                f"Started! Villager #{v['id']} | Lectern {lpos} | {inv_mode} | "
                f"Goals ({session.price_mode}): {session.describe_rules()}"
            )
            return

        if cmd == "inspect":
            close_to_playing(client)
            v = find_villager(client, session.villager_id if session.villager_pinned else None, radius=8.0)
            if not v:
                reply("No villager found within 8 blocks.")
                return
            offers = open_and_read_trades(client, int(v["id"]), args.ui_delay, ocr, tmp_shot, args.debug_ui)
            close_to_playing(client)
            summary = " | ".join(o.summary() for o in offers) if offers else "(no trades detected)"
            reply(f"Villager #{v['id']} ({(v.get('villager') or {}).get('profession')}): {summary}")
            return

        if cmd == "add":
            specs = _split_goal_specs(rest)
            if not specs:
                reply("Usage: add <enchant[:lvl[:price]]>, e.g. 'add mending min, sharpness 5 17'")
                return
            added: list[TargetRule] = []
            for sp in specs:
                rule = parse_target_spec(sp, strict_enchant=True)
                # Replace any existing rule for the same enchant+level to avoid duplicates
                session.rules = [
                    r for r in session.rules
                    if not (r.enchant == rule.enchant and r.min_level == rule.min_level)
                ]
                session.rules.append(rule)
                added.append(rule)
            reply(
                f"Added: {', '.join(r.describe() for r in added)} | "
                f"Active ({len(session.rules)}): {session.describe_rules()}"
            )
            return

        if cmd == "set":
            specs = _split_goal_specs(rest)
            if not specs:
                reply("Usage: set <spec1, spec2>, e.g. 'set sharpness min, effi min'")
                return
            new_rules = [parse_target_spec(sp, strict_enchant=True) for sp in specs]
            session.rules = new_rules
            reply(f"Goals replaced ({len(session.rules)}): {session.describe_rules()}")
            return

        if cmd in ("remove", "rm", "del"):
            if not rest:
                reply("Usage: remove <enchant>, e.g. 'remove mending'")
                return
            targets_to_rm = [normalize_enchant_id(x) for x in _split_goal_specs(rest)]
            before = len(session.rules)
            session.rules = [r for r in session.rules if r.enchant not in targets_to_rm]
            removed_cnt = before - len(session.rules)
            if not session.rules and session.running:
                session.running = False
                session.interrupted = True
            reply(
                f"Removed {removed_cnt} goal(s). Active ({len(session.rules)}): {session.describe_rules()}"
                + (" (paused - no goals left)" if not session.rules else "")
            )
            return

        if cmd == "clear":
            session.rules.clear()
            if session.running:
                session.running = False
                session.interrupted = True
            reply("Cleared all goals and paused.")
            return

        if cmd in ("pricemode", "price-mode", "price"):
            mode = rest.strip().lower()
            if mode not in ("base", "adjusted"):
                reply("Usage: pricemode base | adjusted")
                return
            session.price_mode = mode
            reply(f"Price mode set to '{mode}'.")
            return

        if cmd in ("here", "sethome"):
            close_to_playing(client)
            session.capture_home(client)
            session.lectern_pos = None
            session.lectern_pinned = False
            session.villager_id = None
            session.villager_pinned = False
            session.interrupted = True
            l_found = find_lectern(client, radius=6)
            v_found = find_villager(client, None, radius=8.0)
            p = session.home_pos
            p_str = f"({p[0]:.1f}, {p[1]:.1f}, {p[2]:.1f})" if p else "unknown"
            reply(
                f"Home set to {p_str} | nearest lectern={l_found or 'none'} | "
                f"nearest villager={('#' + str(v_found['id'])) if v_found else 'none'}"
            )
            return

        if cmd == "lectern":
            toks = rest.split()
            if len(toks) == 1 and toks[0].lower() == "auto":
                session.lectern_pos = None
                session.lectern_pinned = False
                session.interrupted = True
                reply("Lectern reset to auto-detect.")
                return
            if len(toks) == 3:
                lx, ly, lz = int(toks[0]), int(toks[1]), int(toks[2])
                session.lectern_pos = (lx, ly, lz)
                session.lectern_pinned = True
                session.interrupted = True
                reply(f"Lectern pinned to ({lx}, {ly}, {lz}).")
                return
            reply("Usage: lectern <X> <Y> <Z> | lectern auto")
            return

        if cmd == "villager":
            toks = rest.split()
            if len(toks) == 1 and toks[0].lower() == "auto":
                session.villager_id = None
                session.villager_pinned = False
                session.interrupted = True
                reply("Villager reset to auto-detect.")
                return
            if len(toks) == 1 and toks[0].lstrip("#").isdigit():
                vid = int(toks[0].lstrip("#"))
                session.villager_id = vid
                session.villager_pinned = True
                session.interrupted = True
                reply(f"Villager pinned to #{vid}.")
                return
            reply("Usage: villager <entity_id> | villager auto")
            return

        if cmd == "look":
            toks = rest.split()
            if len(toks) != 2:
                reply("Usage: look <yaw> <pitch>")
                return
            yaw, pitch = float(toks[0]), float(toks[1])
            close_to_playing(client)
            client.cmd(f"look {yaw:.3f} {pitch:.3f}")
            ensure_sneaking(client)
            session.home_yaw = yaw
            session.home_pitch = pitch
            reply(f"Looking at yaw={yaw:.1f}, pitch={pitch:.1f}.")
            return

        if cmd == "sneak":
            val = rest.strip().lower()
            if val in ("on", "true", "1"):
                client.keep_sneak = True
                ensure_sneaking(client)
                reply("Always-sneak enabled (holding shift).")
            elif val in ("off", "false", "0"):
                client.keep_sneak = False
                release_sneak(client)
                reply("Always-sneak disabled.")
            else:
                reply(f"Always-sneak is {'ON' if client.keep_sneak else 'OFF'}. Usage: sneak on|off")
            return

        if cmd in ("pos", "goto", "move", "come"):
            session.running = False
            session.interrupted = True
            close_to_playing(client)

            toks = rest.split()
            direct_flag = ""
            if toks and toks[-1].lower() in ("direct", "--direct"):
                direct_flag = " --direct"
                toks.pop()

            target_xyz: tuple[float, float, float] | None = None
            near_r = 0.5
            if cmd == "come" or (len(toks) == 1 and not re.match(r"^-?\d+(\.\d+)?$", toks[0])):
                pname = sender if cmd == "come" else toks[0]
                ent = _find_player_entity(client, pname, radius=64.0)
                if not ent or not isinstance(ent.get("pos"), list) or len(ent["pos"]) != 3:
                    reply(f"Cannot see player '{pname}' within 64 blocks.")
                    return
                ep = ent["pos"]
                target_xyz = (float(ep[0]), float(ep[1]), float(ep[2]))
                near_r = 1.5
            elif len(toks) == 3:
                target_xyz = (float(toks[0]), float(toks[1]), float(toks[2]))
            else:
                reply("Usage: pos <X> <Y> <Z> [direct] | goto <player> | come")
                return

            tx, ty, tz = target_xyz
            reply(f"Walking to ({tx:.1f}, {ty:.1f}, {tz:.1f})...")
            res = client.cmd(f"goto {tx:.2f} {ty:.2f} {tz:.2f} --near {near_r:.1f}{direct_flag} --timeout 45")
            ensure_sneaking(client)
            session.capture_home(client)
            session.lectern_pos = None
            session.lectern_pinned = False
            session.villager_id = None
            session.villager_pinned = False
            l_found = find_lectern(client, radius=6)
            v_found = find_villager(client, None, radius=8.0)
            p = session.home_pos
            p_str = f"({p[0]:.1f}, {p[1]:.1f}, {p[2]:.1f})" if p else str(res.get("position"))
            reply(
                f"Arrived at {p_str} | nearest lectern={l_found or 'none'} | "
                f"nearest villager={('#' + str(v_found['id'])) if v_found else 'none'}. Send 'start' to begin."
            )
            return

        reply(f"Unknown command '{cmd}'. Send 'help' for commands.")
    except (ValueError, HorizonError) as exc:
        reply(f"Error: {exc}")


def poll_and_process_messages(
    client: HorizonClient,
    session: RerollSession,
    msg_ctrl: MsgController | None,
    ocr: WindowsOcrWorker | None,
    tmp_shot: str,
    args: argparse.Namespace,
    new_chat_hint: int = 0,
) -> bool:
    """Poll /msg whispers and execute any commands. Returns True if rolling was interrupted."""
    if msg_ctrl is None:
        return False
    session.interrupted = False
    cmds = msg_ctrl.poll(client, new_chat_hint=new_chat_hint)
    for sender, body in cmds:
        handle_msg_command(client, session, msg_ctrl, sender, body, ocr, tmp_shot, args)
        if session.quit_requested:
            return True
    return session.interrupted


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
        help="Repeatable target spec 'enchant[:min_level[:max_price|min]]', e.g. --target mending:1:10 --target sharpness:5:min",
    )
    p.add_argument("--match", help="Case-insensitive regex/substring match against raw trade text/tooltip.")
    p.add_argument("--lectern", nargs=3, type=int, metavar=("X", "Y", "Z"), help="Lectern block coordinates (auto-detected if omitted).")
    p.add_argument("--villager", type=int, help="Villager entity ID (auto-detected nearest adult unlocked villager if omitted).")
    p.add_argument("--sneak", action="store_true", help="Keep sneaking at all times (now enabled by default; retained for compatibility).")
    p.add_argument("--no-sneak", action="store_true", help="Disable always-sneak mode (stand up instead of holding shift).")
    p.add_argument("--no-collect", action="store_true", help="Do not run `collect` if a broken lectern is out of pickup range.")
    p.add_argument("--min-durability", type=int, default=25, help="Stop before axe durability falls below this value (default: 25).")
    p.add_argument("--ui-delay", type=float, default=0.25, help="Seconds to wait after opening trade menu (default: 0.25).")
    p.add_argument("--max-attempts", type=int, default=0, help="Maximum reroll cycles (0 = unlimited).")
    p.add_argument("--close-on-match", action="store_true", help="Close the trade UI after finding a match (default: leave it open).")
    p.add_argument("--stop-on-pause", action="store_true", help="Exit if you open the pause menu instead of waiting.")
    p.add_argument("--inspect", action="store_true", help="Dry-run: open nearest villager, read trades, and exit.")
    p.add_argument("--debug-ui", action="store_true", help="Print raw OCR lines on every roll.")
    p.add_argument(
        "--msg-control",
        action="store_true",
        help="Enable full remote control via in-game /msg whispers (goals, position, start/stop).",
    )
    p.add_argument(
        "--allow-sender",
        action="append",
        default=[],
        help="Repeatable Minecraft username allowed to control the bot via /msg (use '*' to allow anyone). Required with --msg-control.",
    )
    p.add_argument(
        "--idle",
        action="store_true",
        help="With --msg-control, start paused/idle waiting for a /msg 'start' command.",
    )
    p.add_argument(
        "--on-match-cmd",
        help="Optional command to execute when a match is found (receives MATCH_TRADE, MATCH_RULE, MATCH_ROLL env vars).",
    )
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

    if args.msg_control and not args.allow_sender:
        print(
            "Error: --msg-control requires at least one --allow-sender <username> "
            "(or --allow-sender '*' to allow any account).",
            file=sys.stderr,
        )
        return 2

    if not args.inspect and not rules and not args.msg_control:
        print(
            "Error: specify at least one target (--enchant, --target, or --match), "
            "or use --inspect / --msg-control.",
            file=sys.stderr,
        )
        return 2

    client = HorizonClient(control_path=args.control_file, keep_sneak=not args.no_sneak)
    ocr: WindowsOcrWorker | None = WindowsOcrWorker() if os.name == "nt" else None
    tmp_shot = os.path.join(tempfile.gettempdir(), "horizon-librarian-tooltip.png")
    msg_ctrl: MsgController | None = MsgController(args.allow_sender) if args.msg_control else None

    try:
        client.connect()
        hello = client.cmd("hello")
        print(f"Connected to Horizon {hello.get('release')} (protocol {hello.get('protocol')})")
        ensure_sneaking(client)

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

        ev_init = client.cmd("events")
        session = RerollSession(
            rules=rules,
            price_mode=args.price_mode,
            running=(not args.idle) and bool(rules),
            lectern_pos=tuple(args.lectern) if args.lectern else None,
            lectern_pinned=bool(args.lectern),
            villager_id=args.villager,
            villager_pinned=(args.villager is not None),
            last_seq=int(ev_init.get("last", 0)),
        )
        session.capture_home(client)

        if msg_ctrl is not None:
            msg_ctrl.sync_baseline(client)
            allowed_disp = ", ".join(msg_ctrl.allowed_raw)
            print(f"Remote /msg control ENABLED (allowed senders: {allowed_disp})")

        if session.running:
            try:
                lpos, villager = session.resolve_station(client)
                vinfo = villager.get("villager") or {}
                print(
                    f"Target villager: #{villager['id']} "
                    f"(profession={vinfo.get('profession')}, distance={villager.get('distance', 0):.1f})"
                )
                print(f"Lectern position: {lpos}")
                print(f"Looking for: {session.describe_rules()} (price mode: {session.price_mode})")
                print(f"Trade read mode: {_format_inventory_read_mode(client)}")
            except HorizonError as exc:
                if msg_ctrl is not None:
                    print(f"Startup note ({exc}) — starting IDLE waiting for /msg commands.", flush=True)
                    session.running = False
                else:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
        else:
            print(f"Starting IDLE — waiting for /msg commands (goals: {session.describe_rules()}).")

        print("Press Ctrl+C in this terminal at any time to stop.\n", flush=True)

        while not session.quit_requested:
            session.last_seq, chat_hint = check_safety(client, session.last_seq, args.stop_on_pause)
            if poll_and_process_messages(client, session, msg_ctrl, ocr, tmp_shot, args, new_chat_hint=chat_hint):
                if session.quit_requested:
                    break
                continue

            if not session.running:
                ensure_sneaking(client)
                time.sleep(0.35)
                continue

            if args.max_attempts != 0 and session.attempt >= args.max_attempts:
                if msg_ctrl is not None:
                    msg = f"Reached --max-attempts ({args.max_attempts}) without a match. Now IDLE."
                    print(msg, flush=True)
                    msg_ctrl.notify(client, msg)
                    session.running = False
                    continue
                print(f"Reached --max-attempts ({args.max_attempts}) without finding a match.")
                return 1

            try:
                if session.lectern_pos is None or session.villager_id is None:
                    session.resolve_station(client)
                assert session.lectern_pos is not None and session.villager_id is not None
                lx, ly, lz = session.lectern_pos
                vid = session.villager_id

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
                    session.attempt += 1
                    offers = open_and_read_trades(client, vid, args.ui_delay, ocr, tmp_shot, args.debug_ui)
                    summary = " | ".join(o.summary() for o in offers) if offers else "(no trades detected)"
                    print(f"[#{session.attempt}] {summary}", flush=True)

                    matched_pair: tuple[ParsedOffer, TargetRule] | None = None
                    for offer in offers:
                        for rule in session.rules:
                            if matches_target(offer, rule, price_mode=session.price_mode):
                                matched_pair = (offer, rule)
                                break
                        if matched_pair is not None:
                            break

                    if matched_pair is not None:
                        offer, rule = matched_pair
                        print("\n" + "=" * 60)
                        print(f"MATCH FOUND on roll #{session.attempt}!")
                        print(f"  Rule:  {rule.describe()} ({session.price_mode} price)")
                        print(f"  Trade: {offer.summary()}")
                        print("=" * 60, flush=True)
                        if args.close_on_match:
                            close_to_playing(client)
                        beep_alert()
                        if args.on_match_cmd:
                            try:
                                env = os.environ.copy()
                                env["MATCH_TRADE"] = offer.summary()
                                env["MATCH_RULE"] = rule.describe()
                                env["MATCH_ROLL"] = str(session.attempt)
                                subprocess.Popen(args.on_match_cmd, shell=True, env=env)
                                print(f"  Triggered --on-match-cmd.", flush=True)
                            except Exception as exc:
                                print(f"  Warning: --on-match-cmd failed: {exc}", flush=True)
                        if msg_ctrl is not None:
                            msg_ctrl.notify(
                                client,
                                f"MATCH FOUND on roll #{session.attempt}! {offer.summary()} "
                                f"(rule: {rule.describe()}). Trade UI open — paused & waiting for /msg.",
                            )
                            session.running = False
                            continue
                        return 0

                    close_to_playing(client)

                # Check for /msg right after inspecting trades so 'stop' reacts before breaking lectern
                session.last_seq, chat_hint = check_safety(client, session.last_seq, args.stop_on_pause)
                if poll_and_process_messages(client, session, msg_ctrl, ocr, tmp_shot, args, new_chat_hint=chat_hint):
                    continue
                if not session.running or session.quit_requested:
                    continue

                # Step 1: Break lectern if present
                blk = client.cmd(f"block {lx} {ly} {lz}")
                blk_name = str(blk.get("block") or blk.get("state") or "")
                if "lectern" in blk_name:
                    inv = client.cmd("inventory")
                    axe_slot, _, _ = find_best_axe_slot(inv, args.min_durability)
                    if axe_slot is not None:
                        client.cmd(f"select {axe_slot + 1}")
                    client.cmd(f"break {lx} {ly} {lz} --timeout 10")
                    ensure_sneaking(client)

                    drop_start = time.time()
                    warned_drop = False
                    aborted_wait = False
                    while True:
                        session.last_seq, chat_hint = check_safety(client, session.last_seq, args.stop_on_pause)
                        if poll_and_process_messages(client, session, msg_ctrl, ocr, tmp_shot, args, new_chat_hint=chat_hint):
                            aborted_wait = True
                            break
                        if not session.running or session.quit_requested:
                            aborted_wait = True
                            break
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
                    if aborted_wait:
                        continue

                # Step 2: Place lectern back (making sure we're clear of the lectern cell first)
                lectern_slot = ensure_lectern_in_hotbar(
                    client,
                    allow_collect=not args.no_collect,
                    lectern_pos=(lx, ly, lz),
                    home_pos=session.home_pos,
                    home_yaw=session.home_yaw,
                    home_pitch=session.home_pitch,
                )
                ensure_clear_of_block(client, lx, ly, lz, session.home_pos)
                client.cmd(f"select {lectern_slot + 1}")
                sneak_flag = " --sneak" if client.keep_sneak else ""
                try:
                    client.cmd(f"place {lx} {ly} {lz}{sneak_flag}")
                except HorizonError as exc:
                    print(f"  Place failed ({exc}), stepping back and retrying...", flush=True)
                    return_to_home(client, session.home_pos, session.home_yaw, session.home_pitch, (lx, ly, lz))
                    time.sleep(0.3)
                    client.cmd(f"place {lx} {ly} {lz}{sneak_flag}")
                ensure_sneaking(client)
                if session.home_yaw is not None and session.home_pitch is not None:
                    client.cmd(f"look {session.home_yaw:.3f} {session.home_pitch:.3f}")

                # Step 3: Wait for villager to claim lectern and become librarian
                claim_start = time.time()
                warned_work_hours = False
                missing_ticks = 0
                while True:
                    session.last_seq, chat_hint = check_safety(client, session.last_seq, args.stop_on_pause)
                    if poll_and_process_messages(client, session, msg_ctrl, ocr, tmp_shot, args, new_chat_hint=chat_hint):
                        break
                    if not session.running or session.quit_requested:
                        break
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

            except HorizonError as exc:
                # In --msg-control mode, recover to IDLE and notify controller unless player hurt/dead/disconnected
                err_msg = str(exc)
                if msg_ctrl is not None and "Safety abort" not in err_msg and "Control socket closed" not in err_msg:
                    print(f"\nPaused due to error: {err_msg}", flush=True)
                    session.running = False
                    try:
                        close_to_playing(client)
                    except Exception:
                        pass
                    msg_ctrl.notify(client, f"Paused (error): {err_msg}")
                    continue
                raise

        return 0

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
        if client.keep_sneak and client.sock is not None:
            release_sneak(client)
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
