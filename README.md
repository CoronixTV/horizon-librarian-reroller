# Horizon Librarian Reroller

AFK Minecraft Librarian villager trade reroller built for Horizon via its local `horizon-ctl` control socket.

Automatically breaks and replaces a lectern in front of an unlocked novice villager, inspects the librarian's offers, plays an alert sound, and leaves the trade menu open as soon as a matching trade appears.

## Features

- **Direct control socket integration** — connects to `%TEMP%\horizon-control.json` (Windows) or `$HORIZON_CONTROL` / `/tmp/horizon-control.sock`.
- **Two trade-reading modes:**
  1. **Exact game data (`slot-650`, recommended):** Carry **Emeralds + 1 Book** in your inventory. Clicking each novice trade row auto-fills the preview slot and reads exact `minecraft:stored_enchantments` data directly from the game (without ever buying or locking the villager).
  2. **Automatic Tooltip OCR fallback (Windows):** Works with 0 emeralds/books by hovering each result icon, capturing a single overwritten temporary screenshot (`%TEMP%\horizon-librarian-tooltip.png`, deleted on exit), reading the tooltip with Windows WinRT OCR, and decoding Minecraft's 5×7 emerald price digits directly from pixels. *(Note: Windows OCR can occasionally misread pixel Roman numerals `IV`/`V`; carrying emeralds + 1 book avoids OCR completely for enchantments and levels.)*
- **Base vs. modified price awareness** — reads both the struck-through unmodified base price (`--price-mode base`, default) and the discounted/penalized price (`--price-mode adjusted`).
- **Multiple targets (OR matching)** — hunt for several enchantments/levels/prices at once with repeatable `--target` flags (including `:min` / `min` shorthand for Minecraft's exact cheapest base price).
- **In-game `/msg` remote control (`--msg-control`)** — authorized Minecraft accounts can whisper the AFK player to change goals, move to a new position (or walk over to a player with `come`), pin/auto-detect villagers & lecterns, inspect trades, and start/stop/quit remotely.
- **Safety checks** — stops on hurt/death events or before your axe drops below `--min-durability` (default `25`), refuses to reroll locked villagers (`level > 1`), auto-collects forward-bouncing lecterns, and pauses/exits cleanly if you open the pause menu.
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

# Start with full in-game /msg remote control (allow one or more trusted accounts)
python librarian_reroller.py --msg-control --allow-sender CoronixTV --allow-sender FriendAcc --idle
```

## In-Game `/msg` Remote Control

Start the script with `--msg-control` and one or more `--allow-sender <username>` flags (use `--allow-sender '*'` to allow any player). Public chat messages cannot spoof whispers — incoming whispers are verified via Minecraft's `commands.message.display.incoming` chat component (English & German supported).

Send whispers to the AFK account with `/msg <bot> <command>`:

| Command | Action |
|---|---|
| `start` / `resume` / `go` | Start (or resume) rerolling with current goals & station |
| `stop` / `pause` | Pause rerolling cleanly and stay listening |
| `quit` / `exit` | Shut down the script |
| `status` | Report state, roll count, position, villager/lectern, read mode, and goals |
| `inspect` | Open nearest/pinned villager and reply with its current trades |
| `goals` | List active target rules |
| `add <spec,...>` | Add goal(s), e.g. `add mending min, sharpness 5 17, effi min` |
| `set <spec,...>` | Replace all goals, e.g. `set unbreaking 3 min, fortune 3 min` |
| `remove <ench>` | Remove goal(s) by enchantment name (e.g. `remove mending`) |
| `clear` | Clear all goals and pause |
| `pricemode base\|adjusted` | Switch price comparison between unmodified base and adjusted prices |
| `pos <x> <y> <z> [direct]` | Pause, walk to new coordinates, update home, and reset villager/lectern to auto |
| `come` / `goto <player>` | Pause and walk to the sender (or named player within 64 blocks) |
| `here` | Save current position as home and reset villager/lectern to auto-detect |
| `lectern <x y z\|auto>` | Pin lectern coordinates or reset to auto-detect |
| `villager <id\|auto>` | Pin villager entity ID or reset to auto-detect |
| `look <yaw> <pitch>` | Face a specific direction and save it as home look direction |
| `sneak on\|off` | Toggle always-sneak mode (on by default) |
| `help` | Whisper back the command summary |

> **Tip:** On match found in `--msg-control` mode, the bot beeps, whispers the winning trade back to you, and pauses in `IDLE` mode instead of exiting — so another account can lock in the trade, move the bot (`come` or `pos X Y Z`), update goals (`remove ...`), and `start` the next villager hands-free.

## Key CLI Options

| Flag | Description |
|---|---|
| `--inspect` | Open nearest villager, print parsed trades, and exit |
| `--enchant NAME` | Target enchantment name (e.g. `mending`, `unbreaking`, `reparatur`) |
| `--level N` | Minimum enchantment level (used with `--enchant`) |
| `--max-price N` | Maximum emerald price allowed |
| `--target SPEC` | Repeatable `enchant[:min_level[:max_price\|min]]` rule (logical OR) |
| `--price-mode {base,adjusted}` | Compare max price against unmodified `base` price (default) or `adjusted` price |
| `--lectern X Y Z` | Pin lectern block coordinates (auto-detected within 6 blocks if omitted) |
| `--villager ID` | Pin villager entity ID (auto-detected nearest unlocked adult if omitted) |
| `--no-sneak` | Disable always-sneak mode (by default the script keeps `shift` held at all times) |
| `--min-durability N` | Stop before axe durability drops below `N` (default: `25`) |
| `--close-on-match` | Close the trade screen when a match is found (default: leave open) |
| `--stop-on-pause` | Exit instead of waiting if the game is paused |
| `--debug-ui` | Print raw OCR lines on every roll |
| `--msg-control` | Enable full remote control via in-game `/msg` whispers |
| `--allow-sender NAME` | Repeatable username allowed to send `/msg` commands (required with `--msg-control`) |
| `--idle` | With `--msg-control`, start paused/idle waiting for `/msg ... start` |
