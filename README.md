# iRacing Overlay: Relative + Standings

A lightweight overlay in the style of RaceLab. It reads iRacing's live telemetry through the official shared-memory SDK, using `pyirsdk`.

![Relative](assets/preview_relative.png)
![Standings](assets/preview_standings.png)

## Quick start (no Python needed)
Download `iRacingOverlay-windows.zip` from the **Releases** page and unzip it. Keep the whole `iRacingOverlay` folder together, because the exe needs the `_internal` folder beside it. Run `Demo.bat` to see a simulated race, or `iRacingOverlay.exe` for the real thing. Windows SmartScreen may warn you because the exe isn't signed: choose *More info → Run anyway*.

Every push to `main` updates the **Latest build** release. Pushing a `v*` tag (e.g. `v0.1.0`) creates a versioned release.

## Run from source (Windows, one-off)
1. Install Python 3.10+ from python.org and tick **"Add Python to PATH"**.
2. Unzip this folder anywhere.
3. Double-click **`demo.bat`** to check it works. It shows a fake multi-class race, so iRacing doesn't need to be running.
4. Double-click **`start_overlay.bat`** for the real thing. Start it before or after iRacing; it waits for a connection.

In iRacing, set the display mode to **Borderless Windowed** (Options → Graphics). No overlay can draw over exclusive fullscreen.

## Using it
- **Drag** a panel to move it. Its position is saved to `overlay_config.json`.
- **Right-click** a panel to lock positions, show or hide panels, change opacity or text size, or quit.

## What it shows
**Relative**: the cars nearest you on track, ahead and behind, with on-track gaps in seconds. Each row also shows class, number, licence, iRating and a pit flag.
- Red name: the car is laps ahead of you, so let it by.
- Blue name: you've lapped this car.

**Standings**: a stats bar for you at the top shows:
- class position
- current lap (out of the total in lap races)
- time and estimated laps remaining
- incidents against the limit (amber at half, red near DQ)
- fuel in litres and laps of fuel left, learned from your last 5 green laps
- last and best lap
- projected iRating change if the race ended now, using the community formula, so it's an estimate

The title bar takes the colour of the current flag (yellow, blue, white, chequered, red, black, meatball).

Below the bar, the table is grouped by class, fastest class first, with gap to the class leader, interval to the car ahead, and last and best laps. The overall fastest lap is shown in purple. Big classes are trimmed to the top 3 plus the cars around you. The header shows the session type and the time or laps remaining.

## Tweaks
Edit `overlay_config.json`, which is created after the first move, to change:
- how many cars show ahead and behind (`ahead`, `behind`)
- how classes are trimmed (`top_per_class`, `around_player`, `max_rows_per_class`)
