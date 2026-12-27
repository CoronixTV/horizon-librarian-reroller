# Horizon Librarian Reroller

AFK Minecraft Librarian villager trade reroller built for Horizon via its local `horizon-ctl` control socket.

Automatically breaks and replaces a lectern in front of an unlocked novice villager, inspects the librarian's offers, plays an alert sound, and leaves the trade menu open as soon as a matching trade appears.

## Features

- **Direct control socket integration** — connects to `%TEMP%\horizon-control.json` (Windows) or `$HORIZON_CONTROL` / `/tmp/horizon-control.sock`.
- **Two trade-reading modes:**
  1. **Exact game data (`slot-650`, recommended):** Carry **Emeralds + 1 Book** in your inventory. Clicking each novice trade row auto-fills the preview slot and reads exact `minecraft:stored_enchantments` data directly from the game (without ever buying or locking the villager).
  2. **Automatic Tooltip OCR fallback (Windows):** Works with 0 emeralds/books by hovering each result icon, capturing a single overwritten temporary screenshot (`%TEMP%\horizon-librarian-tooltip.png`, deleted on exit), reading the tooltip with Windows WinRT OCR, and decoding Minecraft's 5×7 emerald price digits directly from pixels. *(Note: Windows OCR can occasionally misread pixel Roman numerals `IV`/`V`; carrying emeralds + 1 book avoids OCR completely for enchantments and levels.)*
- **Base vs. modified price awareness** — reads both the struck-through unmodified base price (`--price-mode base`, default) and the discounted/penalized price (`--price-mode adjusted`).
- **Multiple targets (OR matching)** — hunt for several enchantments/levels/prices at once with repeatable `--target` flags.
- **Safety checks** — stops before your axe drops below `--min-durability` (default `25`), refuses to reroll locked villagers (`level > 1`), auto-collects forward-bouncing lecterns, and pauses/exits cleanly if you open the pause menu.
- **English & German enchantment aliases** supported.

## Requirements

- Horizon client with **Agent Control** enabled (`Options → Horizon Settings → AI Agent`)
- Python 3.10+ (standard library only; no `pip` dependencies)
- Windows (only needed for the WinRT OCR fallback / `winsound` alert; exact `slot-650` mode works cross-platform)

## Usage

Stand next to an unlocked novice villager with a lectern placed in front of them and an axe in your hotbar.

```bash
# Dry-run: inspect the nearest villager's current trades
python librarian_reroller.py --inspect

# Reroll until Mending appears at any price
python librarian_reroller.py --enchant mending

# Reroll until Mending costs at most 10 emeralds (cheapest base price)
python librarian_reroller.py --enchant mending --max-price 10

# Hunt multiple targets at once (enchant[:min_level[:max_price]])
python librarian_reroller.py \
  --target mending:1:10 \
  --target unbreaking:3:11 \
  --target sharpness:5:17 \
  --target efficiency:5:17

# Pin a specific lectern coordinate and villager entity ID
python librarian_reroller.py --lectern -1863 -55 1597 --villager 542314 --enchant mending --max-price 10
```

## Key CLI Options

| Flag | Description |
|---|---|
| `--inspect` | Open nearest villager, print parsed trades, and exit |
| `--enchant NAME` | Target enchantment name (e.g. `mending`, `unbreaking`, `reparatur`) |
| `--level N` | Minimum enchantment level (used with `--enchant`) |
| `--max-price N` | Maximum emerald price allowed |
| `--target SPEC` | Repeatable `enchant[:min_level[:max_price]]` rule (logical OR) |
| `--price-mode {base,adjusted}` | Compare max price against unmodified `base` price (default) or `adjusted` price |
| `--lectern X Y Z` | Pin lectern block coordinates (auto-detected within 6 blocks if omitted) |
| `--villager ID` | Pin villager entity ID (auto-detected nearest unlocked adult if omitted) |
| `--min-durability N` | Stop before axe durability drops below `N` (default: `25`) |
| `--close-on-match` | Close the trade screen when a match is found (default: leave open) |
| `--stop-on-pause` | Exit instead of waiting if the game is paused |
| `--debug-ui` | Print raw OCR lines on every roll |
