# Training Analyze

A personal training analysis tool for Garmin users. It downloads your activities from Garmin Connect and lets you dig into laps and intervals: split each interval into phases, make histograms, compare reps, check HR/power zones and see a map of the track. It also shows your Garmin calendar with training load (TSS, CTL, ATL, TSB), and uploads structured workouts, one at a time or a whole week, to Garmin Connect.

It comes with three front ends. They share the same screens and keys:

| Front end | Start with | What it is |
| --- | --- | --- |
| Terminal (TUI) | `run.sh` / `run.bat` | Keyboard-driven app in the terminal (the main one) |
| Desktop (GUI) | `run_gui.sh` / `run_gui.bat` | Native window (Qt) with charts and a slippy map |
| Web | `run_web.sh` / `run_web.bat` | Opens in your browser, only reachable from your own computer |

> This tool uses the **unofficial** Garmin Connect API (the [`garminconnect`](https://github.com/cyberjunky/python-garminconnect) library). It is not affiliated with Garmin. If Garmin changes its API, things can break until the library is updated.

## Requirements

- **Python 3.12 or newer**
- A **Garmin Connect** account
- An internet connection. You need it to sync, to get map tiles from OpenStreetMap and to upload workouts. Activities you have already synced work offline.

## Installation

Clone or download this repository, then follow the steps for your system. The installer creates a private Python environment in `.venv/` inside the project folder and installs everything into it. Nothing is installed system-wide.

### macOS

1. Install Python 3.12+. Use [Homebrew](https://brew.sh) (`brew install python@3.12`) or the installer from [python.org](https://www.python.org/downloads/macos/).
2. Open **Terminal** in the project folder and run:

   ```bash
   ./install.sh
   ```

   If you get "permission denied" (this can happen when you downloaded a zip), run `bash install.sh` instead, and use `bash run.sh` and so on below.
3. Start the app:

   ```bash
   ./run.sh        # terminal app
   ./run_gui.sh    # desktop app
   ./run_web.sh    # web app in your browser
   ```

### Linux

1. Install Python 3.12+ with the venv module. On Ubuntu/Debian:

   ```bash
   sudo apt install python3 python3-venv
   ```

   On older distributions that ship Python below 3.12, install a newer one, e.g. with `pyenv` or the deadsnakes PPA.
2. Optional extras:
   - **Desktop app on Ubuntu/Debian:** Qt needs `sudo apt install libxcb-cursor0`.
   - **Copy key (`y`) in the terminal app:** install a clipboard tool. Use `wl-clipboard` on Wayland, or `xclip`/`xsel` on X11.
3. In the project folder:

   ```bash
   ./install.sh
   ./run.sh        # terminal app
   ./run_gui.sh    # desktop app
   ./run_web.sh    # web app in your browser
   ```

### Windows

1. Install Python 3.12+ from [python.org](https://www.python.org/downloads/windows/). Keep the **"py launcher"** option ticked.
2. Double-click `install.bat`, or run it from a terminal in the project folder:

   ```bat
   install.bat
   ```

3. Start the app by double-clicking one of these, or run it from a terminal:
   - `run.bat`: terminal app. Use **Windows Terminal**; the old console window draws the charts badly.
   - `run_gui.bat`: desktop app
   - `run_web.bat`: web app in your browser

### Updating

Pull or download the new version, then run `install.sh` / `install.bat` again to update the dependencies.

## First start: logging in

On the first start you will see a login screen. Enter your Garmin Connect email and password. If your account uses two-factor authentication, the app then asks for the code Garmin sends you.

Your password is **not** stored. After login the app saves Garmin session tokens in `.garmin_session/`, and you stay logged in until they expire. To log out, delete that folder. **Treat it like a password: don't share it or commit it.**

Then press **`s` (Sync)** to download your activities. The first sync downloads every activity file, so it can take a while.

## Using it

Every screen lists its keys in the footer at the bottom. In the desktop and web apps you can also click them. `Esc` goes back and `q` quits the terminal app.

### Activities (main screen)

| Key | Action |
| --- | --- |
| `s` | Sync new activities from Garmin Connect |
| `r` | Reprocess: re-read the downloaded files offline after updating this app (keeps your interval marks) |
| `o` | Routes: activities grouped by the route you ran or rode |
| `w` | Workouts: upload planned workouts to Garmin Connect |
| `c` | Calendar & training load for the week |
| `p` | Settings (see below) |
| `x` | Options, for jobs you rarely need: **Sync full history** (your whole Garmin history, not just the last year; asks first; run it again to carry on if Garmin stops it part-way) **Import TPV files** (add TrainingPeaks Virtual recordings that never came through Garmin Connect, see below) and, in the terminal and desktop apps, **Pull data from the server** (see [Testing a new version on the server's data](#testing-a-new-version-on-the-servers-data)) |
| `y` | Copy the table to the clipboard (tab-separated, pastes into a spreadsheet) |
| `Enter` | Open the selected activity |

Use the period drop-down to show only the last 7 or 14 days or 4 weeks (the app remembers your choice), and the sport drop-down to show only running, cycling, swimming and so on. Sync also imports the sets of strength sessions (exercise, reps, weight).

### Settings (`p`)

Stored in `data/settings.json`:
- **Activity list shows:** all activities, or only the last 7 / 14 days / 4 weeks (same as the main screen's period drop-down).
- **Hidden sports:** e.g. strength. Hidden sports aren't listed among activities or as calendar rows, but their training load still counts.
- **Archive past workouts:** moves week plans and workout files whose dates have all passed into `workouts/archive/`.
- **Show archived workouts:** lists the archive on the Workouts screen again.
- **Find physical laps automatically:** turn off to skip loop detection when an activity opens (`p` there still finds them).
- **Week export: running / cycling / swimming splits:** the size each lap is cut into in the training export (`e` in the calendar): a distance (`300m`, `1km`, `25m` — a number followed by `m` means metres here) or a time (`30s`, `2min`, `1:30`). Empty means laps only. Defaults: 300m for runs, 1km for rides, none for swims.

### Activity laps

The laps list has three sections:

- **INTERVALS:** every lap you marked, from any section, in time order, with its phase splits. Laps from a split are prefixed `S`, physical laps `P`, and climbs keep their `C` numbers.
- **LAPS:** your watch's own laps, or a whole-activity split once you type one (e.g. `1km`) and press Split. Reset brings back the watch laps.
- **PHYSICAL:** laps of a repeated loop (track or park laps), found from GPS automatically when the activity opens. The loops are numbered; the way to the loop and the way back show as `in` and `out`.
- **CLIMBS:** the uphill stretches of a run, hike or ride, found on its elevation profile: `C1 5%` is the first climb, averaging 5%. A climb counts from 150 m and +10 m on foot, or 500 m and +20 m on a bike, averaging at least 3%; a short dip on the way doesn't end it. The header gives the total gain and the best VAM (metres climbed per hour). Copy table (`y`) adds each climb's grade, steepest grade, VAM and W/kg; the week export lists the climbs of every activity.

Marks on the watch's laps are saved. Marks on a split, on physical laps or on climbs last until you leave the activity.

| Key | Action |
| --- | --- |
| `m` | Mark or unmark the selected lap as an interval |
| `p` | Detect physical laps again, using the loop radius typed in the split box (e.g. `100`) |
| `i` | Split intervals into phases (shown as 2.1, 2.2, …) |
| `f` | Show interval laps only |
| `h` | Phase time/pace/power histograms |
| `c` | Compare intervals |
| `z` | HR and power zones |
| `w` | Power: a ride's power metrics, and its power sources compared (see below); `g` there shows the sources over the ride (terminal app) |
| `g` | Full-size map (desktop and web apps) |
| `M` | Web app: hide or show the map beside the laps (the map button above it does the same). Drag the bar between the laps and the map to resize them; the web app remembers both |
| `t` | Strength sets: exercise, reps, weight, volume and rest of each set (strength sessions) |
| `n` | Note for the coach: how the session felt, what went wrong… It shows under the activity and goes into the training export as the session's `athlete_note` |
| `y` | Copy the table |

**Comparing intervals (`c`)** draws power, HR and speed of the marked intervals over time, distance or % of the interval:

- **Values / vs best** (`v`): the values themselves, or each interval minus the best one (the fastest) at the same point, so progress or fading shows as a line above or below zero.
- **Smoothing** (`s`): raw, or a 5 / 15 / 30 / 60 s moving average (15 s at first).
- Click a chart to fill the screen with it. Click again or press `esc` to bring the others back.
- On a ride merged with its TrainingPeaks Virtual recording, speed is TPV's. An indoor ride without one shows the bike computer's trainer estimate, and the chart title says so.

The split length is typed as a plain number for **metres** (`300`) or with a time unit for **time** (`60s`, `1m`, `1:30`). The **Total** column shows the running time after each lap. It restarts in each section. "Interval only" (`f`) hides the other two sections.

A multisport activity (e.g. a triathlon) shows one section per leg. You can split pool swims the same way as runs and rides.

**Pool swims:** your watch only starts a new lap when you press the lap button, so a set like 12×50m swum without pressing it is recorded as one 600m lap, rests included. The app finds the reps and rests inside such a lap from the watch's per-length data. Rests your watch noticed itself (Auto Rest) always split the lap. Rests it missed are counted into the next length, so a set shows as every second length (for 50s; every fourth for 100s) being several seconds longer than the others; when that pattern is clear over at least 4 reps, the lap is split and the extra time becomes the rest. A split lap's reps are numbered after the watch's lap — `21.1`, `21.2`, … — with `rest` rows between them, so lap numbers still match Garmin Connect. Swims synced before this change are split after a Reprocess (`r`); the server does that by itself overnight. If an activity varies in intensity (a structured workout), the app joins splits that your watch's Auto Lap cut in the middle of a planned interval.

### Calendar & training load

The calendar shows one week of your Garmin Connect calendar: done, planned and missed sessions, with TSS for each.

- **TSS:** estimated from your thresholds in Garmin (FTP, threshold pace, lactate threshold HR), rounded to 5.
- **CTL (fitness):** 42-day average of daily TSS.
- **ATL (fatigue):** 7-day average of daily TSS.
- **TSB (form):** yesterday's CTL minus ATL.
- **Ramp rate:** CTL gained over the week; above about 5–8 is aggressive.
- **ACWR:** ATL ÷ CTL; 0.8–1.3 is the sweet spot, above 1.5 injury risk rises.
- **Monotony:** average daily TSS ÷ its spread; above 2 means too little variation between hard and easy days.
- **Strain:** weekly TSS × monotony.

Each run or ride also shows its **efficiency factor** (power or speed per heartbeat) and **aerobic decoupling** (how much that drops from the first half to the second; under 5% on a long steady session means good aerobic endurance).

| Key | Action |
| --- | --- |
| `[` / `]` | Previous / next week |
| `t` | This week |
| `r` | Refresh from Garmin |
| `m` | Move the selected planned workout to another day of its week, in Garmin Connect (your watch gets it on its next sync) |
| `x` | Cancel the selected planned workout: removes it from the Garmin Connect calendar but keeps it in your workout library (asks first) |
| `l` | Link a planned workout with the activity that carried it out, e.g. Saturday's run done on Sunday, or an activity recorded without the workout on the watch. On a linked row, `l` unlinks them |
| `n` | Note for the coach on the selected session — also on a planned or missed workout ("skipped: sick"). Rows with a note show ✎; the export passes notes on as `athlete_note` |
| `e` | Export this week so far (Monday to today), or the last 1, 4, 12 or 24 full weeks (Monday to Sunday, ending last Sunday), to one JSON file in `exports/` for another AI agent to analyse |

A planned workout counts as done when an activity of the same sport is on the same day. Links override this. They are stored only in this app (`data/plan_links.json`), because Garmin has no such link.

**Export (`e`):** the file is meant for an AI coach that reviews your training and gives feedback. If you're logged in, the app first downloads whatever the period is missing from Garmin (older calendar months, planned workouts, strength sets, your weight/resting HR/VO2max/threshold history). It reads top-down:
- **Guide:** a few lines telling the model what the file is and how to read it.
- **Athlete:** gender, age, height, HR and power zones, current thresholds and fitness.
- **Trend:** one row per week (TSS planned/done, hours, km per sport, intensity split, CTL/ATL/TSB, ACWR, monotony, resting HR, weight).
- **Each week's summary:** sessions done/missed/extra, volume per sport, TSS against plan, time in HR zones and the easy/moderate/hard split, load metrics, that week's weight/resting HR/VO2max/thresholds and W/kg, key sessions, and **flags**. Flags are rule-based hints, such as a high ACWR, a missed session, reps off target, an easy session done too hard, resting HR above its 4-week baseline, or high decoupling.
- **Each session:**
  - **execution:** the plan against what was done, step by step when the workout was followed on the watch. Each step shows its target, the actual pace, grade-adjusted pace, HR, power and NP, a verdict (on target / faster / slower, by how much) and HR recovery in rests. Strength sessions get planned against done sets × reps @ kg per exercise.
  - **planned:** the workout as written.
  - **activity:** what was recorded, with intensity factor, efficiency factor, decoupling, exact time in HR and power zones, and cadence against 166 spm.
  - **Laps and splits:** the activity's laps (its structure, with your interval marks), each split again every 300 m (runs) or 1 km (rides). Laps and splits include min/avg/max HR, power, NP, cadence and, on runs, grade-adjusted pace, ground contact time, vertical oscillation and ratio, and step length.

Values are in seconds, metres, m/s, W and bpm, with paces also as text. The file is compact JSON: about 75 KB for a week, 1 MB for 24 weeks. After this update, press `r` (Reprocess) once on the main screen so rides recorded on two devices also get cadence and running dynamics.

### Workouts

Put workout files in the `workouts/` folder. Each file describes one structured workout (running, cycling, pool swimming or strength training) as JSON, following [`src/workout_schema.json`](src/workout_schema.json). See `workouts/example_6x600.json`, `workouts/example_swim.json` and `workouts/example_strength.json` for examples.

**Strength workouts** (`"sport": "strength"`):
- Each set is a step with an `exercise`, a `reps` duration and optionally `weight_kg`. Rests between sets are `rest` steps, ending on time or the lap button.
- Exercise names come from Garmin's own list, [`src/garmin_exercises.json`](src/garmin_exercises.json), for example `DUMBBELL_BENCH_PRESS` or `goblet squat`; case, spaces and underscores don't matter. With a name from that list, the watch shows the exercise and counts its reps.
- A name Garmin doesn't know is refused, and the error suggests the closest ones.
- A repeat can have `"skip_last_rest": true`, so the last set has no rest after it.

| Key | Action |
| --- | --- |
| `u` | Upload the selected workout (and schedule it, if it has a `schedule_date`) |
| `U` | Upload the whole week of the selected archive (asks first) |
| `x` / `Enter` | Expand or collapse a week |
| `r` | Rescan the folder |

Past plans move to `workouts/archive/` automatically (see Settings). Nothing is deleted, and the app still knows they were uploaded.

**Planning with an AI assistant:** give an AI assistant (ChatGPT, Claude, …) the contents of `src/workout_schema.json` and ask it for workouts that follow it. For strength workouts, give it `src/garmin_exercises.json` as well. The planned strength workouts in the week export use the same shape, so the assistant can start from those. A whole week can come as one `.zip` with one `.json` per workout. Drop the zip into `workouts/`; the app unpacks it and shows it as a collapsible week.

### Power (`w`)

A ride with power gets tiles at the top for normalized power (with IF and VI), TSS from power, work in kJ and W/kg. Its **Power** tab (`w`) shows:

- **Power metrics:** average and max power, normalized power, variability index (NP / average), intensity factor (NP / FTP), TSS, work, W/kg, time above FTP, coasting, and the lowest W′ balance. W′ balance is the Edge's own when it records one; otherwise it is estimated with CP = FTP and W′ = 20 kJ. They are worked out over the moving time, with Garmin's FTP and your weight on the day of the ride.
- **Pedalling,** from the power meter: L/R balance (dual-sided meters), platform centre offset, the power phase and its peak (start → end crank angle), and time out of the saddle with standing and seated power and cadence. A single-sided meter (left pedal only) is labelled as one: its total is the left leg doubled.
- **Peak power:** the best 5 s, 15 s, 30 s, 1, 2, 5, 10, 20, 30 and 60 min, in W, W/kg and % of FTP.

**Two power sources.** The app records where the power came from: the bike's **power meter** (pedals or crank) or the **smart trainer**. A ride has both in three cases:

- TrainingPeaks Virtual paired with both: it writes "Powermeter Power" and "Trainer Power" in its file.
- The Edge on the power meter and TPV or RideCave on the trainer: the two recordings are merged.
- The Edge on the power meter, plus a TPV or RideCave file imported with `x` → Import files.

For such a ride, the Power tab compares the two sources:

- the gap at the same seconds, in W and %;
- the best powers and NP of each source;
- the gap by intensity zone and by lap;
- how far the trainer's reading lags the meter's;
- the drift from the first third of the ride to the last.

It then concludes in plain language. Some examples:

- a trainer 2–5% lower than the meter is ordinary drivetrain loss;
- a trainer reading higher, or more than 5% lower, needs calibrating;
- a gap that grows with intensity is a scaling error, not an offset;
- a gap that changes as the ride goes on is warm-up drift;
- on a single-sided meter, leg imbalance shows up as a gap.

**The same power meter, recorded twice.** When the Edge and the app (TPV or RideCave) both took power from the power meter, the Power tab compares the two recordings instead: **Garmin vs app**. It shows:

- the gap between them, leaving out dropouts;
- dropouts: seconds where one had no reading while the other had power;
- the delay between the two recordings;
- best powers and NP of each.

Two recordings of one meter normally agree within a few tenths of a percent, so a bigger gap points at the recording (dropouts, or an app that smooths power), not at the meter.

**All three at once.** With the Edge on the meter and TPV paired with both the meter and the trainer, the ride has three readings: Garmin's meter, the app's meter and the trainer. The Power tab then shows both comparisons, Garmin vs app first.

**Charts of the sources.** A ride with two or three sources gets two charts on its Power tab, under the conclusions:

- **Power by source:** each source's power over the ride, as 30 s averages.
- **Gap to the power meter:** each other source minus the meter, as 60 s averages, with dropouts left out.

Each source is shifted by its delay, so a point on the charts is the same moment for all of them. This shows where the sources part: for example, a trainer that reads lower in easy riding but higher in the efforts. Click a chart to enlarge it. In the terminal app, press `g` on the Power screen.

RideCave's files don't say which sensor they read. The app counts such a recording as the power meter when it matches the Edge's meter within 1%; otherwise as the trainer. Older merged rides pick this up after Reprocess (`r`).

All the ride's metrics use the power meter whenever it recorded (Garmin's recording, when there are two). `y` copies the whole report as text. The training export carries the same data: an activity's `power` block, its `dual` comparison (meter vs trainer) or `recordings` comparison (Garmin vs app) with conclusions, and each lap and split's `meter_w` / `trainer_w` / `app_w`. These are averaged over the same seconds, the ones all the ride's sources recorded.

Rides merged before this version don't know their power source until a Reprocess (`r`); they show it as "not recorded".

### Pauses, virtual rides and route leaderboards

- **Pauses:** a stop of 10 s or more (no movement, power or cadence) or a gap in the recording counts as a pause. Computed laps, splits and loops, efficiency factor, decoupling and the export use moving time. The activity shows its moving time and where it paused.
- **A ride recorded twice** (e.g. on your Edge and in TrainingPeaks Virtual) shows each device's laps in its own LAPS section, and you can mark intervals in either. TPV laps at the route's lap line, so for a TPV ride the PHYSICAL section is the route's loops: lead-in, loop 1…N and the way out. The route comes from Garmin's title ("TrainingPeaks Virtual - Island Coasts"), and Sync names the route after it. Loop lengths come from the [TPV hub](https://tpvirtualhub.com/map) route list (fetched at most monthly) or, for other worlds, from the repeated lap distance.
- **Importing TPV recordings (`x` → Import TPV files):** Garmin Connect is the only way TPV recordings normally reach the app, so a TPV ride you delete there (to avoid a duplicate) before this copy of the app synced it leaves the ride with the bike computer's trainer distance. To fix that, export your workout files from TrainingPeaks (a `.zip`, up to a year at a time) or copy TPV's own `.fit` files, put them in the `import/` folder, and choose Import TPV files in the Options (`x`). In the web app, the import also lets you upload the files from the browser. Each TPV recording is added to the ride recorded beside it, as if it had synced: TPV's distance, speed, route and loops. A TPV ride with no other recording becomes an activity of its own. Other devices' files in the export are ignored, and running it again only adds what's still missing. TPV's files carry no average HR or power, so those are worked out from the recording. TPV's files don't name the route, so it's named after an earlier ride on the same route or TPV's route list when that's unambiguous; otherwise rename it on the Routes screen. For a **custom route** (one you built from a GPX file, e.g. in TrainingPeaks), put its `.gpx` in `import/` too: the route joins TPV's route list, and every TPV ride without a route name whose GPS follows the GPX track is named after it. It takes the name TPV uses for it when a ride there came from Garmin Connect with one (e.g. "Partynice 2k"), else the GPX's own name. The first import of a year's export takes several minutes.
- **Leaderboards (`b`)** on the Routes screen or in an activity. Each route has two: **Loops** (each loop of the route, e.g. both laps of a 2-lap race) and **Whole route** (each activity start to finish); `w` switches between them. Both rank fastest first by moving time, with pace/speed, power, W/kg on the day and HR. On Loops, `o` shows only each ride's best loop. Mark efforts with `m` (a dot before the rank), then `c` compares them with the fastest one along the distance: the time gap at each point (above zero = behind), and the time lost or gained on each stage (e.g. every 200 m or 1 km). With nothing marked, `c` compares the selected effort.
- **Routes screen filters:** by discipline (running, cycling…) and region: the platform and its world or place, e.g. "Outdoor · Bydgoszcz", "Zwift · Watopia", "TPV · Island", "Indoor video · Praha", or a whole platform ("Zwift · all"). Virtual worlds sit on real coordinates (Zwift's Watopia is off Vanikoro in the Solomon Islands), so the platform comes from the activity's titles and whether it was recorded indoors, not from the map. Sync looks up the place of routes that don't have one yet.

### Right-click menus

In the desktop and web apps, and in the terminal app if it gets mouse clicks, right-click a row in the activity list, laps, calendar or workouts list for its actions: move or cancel a planned workout, link a plan with an activity, mark an interval, open the map, upload a week, and so on. Each entry shows its key. Entries that don't apply to that row are greyed out (desktop/web) or left out (terminal). In the calendar, double-click or Enter on a row opens its activity.

## Running it on a home server

The web app can run on a home server, reachable from your phone and laptop over a VPN. Each athlete gets their own container, password, Garmin login and data. It syncs whenever you open it, and every night it syncs, reprocesses after app updates, and refreshes the calendar. Setup, step by step (Arch Linux, rootless Podman, WireGuard on the router): [`server/SETUP.md`](server/SETUP.md).

The desktop app can show the server instead of the laptop's own data: `./run_gui.sh --server http://<server>:8080`.

### Testing a new version on the server's data

The server updates itself every night, so the laptop can be where a new version is tried first, on the server's real data:

1. On the laptop, in the terminal or desktop app (without `--server`), choose `x` → **Pull data from the server**. Give the server's address (e.g. `http://192.168.88.100:8080`) and its password; both are remembered in `.server_link.json`, readable only by you.
2. The laptop's `data/` and `workouts/` become a copy of the server's. Only files that differ are downloaded, so after the first pull it takes seconds. Files it replaces or removes are moved to `backups/`; the laptop's own data from before the first pull stays in `backups/before-first-pull/`.
3. Press `r` to reprocess the copy with the laptop's version, and check the new features.

Notes, marks and route names made on the laptop are replaced by the next pull, so make lasting ones on the server. The server needs this version (or newer) to offer its data: update it first if the pull says so.

## Options

```bash
./run.sh --theme nord              # terminal app with another Textual theme (e.g. dracula, tokyo-night)
./run_web.sh --port 8080           # web app on another port (default 8000)
./run_web.sh --no-browser          # don't open a browser tab automatically
```

The web app listens on `127.0.0.1` only, so other computers on your network can't reach it. It has access to your Garmin session, so keep it that way.

## Where your data lives

All data stays in the project folder, and git ignores it:

| Folder | Contents |
| --- | --- |
| `.garmin_session/` | Garmin login tokens (private) |
| `data/` | Downloaded activity files, your lap marks and route names, caches (calendar, map tiles, …) |
| `workouts/` | Your workout plans (only the `example_*` files are part of the repo); past ones in `workouts/archive/` |
| `exports/` | Training exports (`e` in the calendar) |
| `import/` | Files for Import TPV files (`x`); you can delete them after importing |

To start over, delete `data/`; the next sync downloads everything again. Deleting `data/` also loses your interval marks and route names.

## Troubleshooting

- **"Python 3.12 or newer is required"**: install a newer Python (see above) and run the installer again. If `.venv/` was created with an older Python, delete it first.
- **".venv not found"**: run `install.sh` / `install.bat` first.
- **Login fails or keeps asking for login**: delete `.garmin_session/` and log in again. Garmin sometimes rate-limits logins; if it does, wait a while before retrying.
- **The first sync is slow**: it downloads and parses every activity file once. Later syncs only fetch new activities.
- **Desktop app on Linux: "Could not load the Qt platform plugin xcb"**: install `libxcb-cursor0` (see the Linux section).
- **Copy (`y`) does nothing in the terminal app**: on Linux, install `wl-clipboard`, `xclip` or `xsel`. Otherwise use a terminal that supports clipboard access (OSC 52), such as Windows Terminal, iTerm2, kitty or WezTerm.
- **Charts look broken in the terminal**: use a terminal with Unicode and true-colour support, and make the window wider. The track outline next to the laps table needs at least 150 columns.

## Credits

- Garmin Connect access: [python-garminconnect](https://github.com/cyberjunky/python-garminconnect)
- Activity files: [fitparse](https://github.com/dtcooper/python-fitparse)
- Map data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors. Tiles are cached locally and fetched sparingly, as the OSM tile policy requires.
- Built with [Textual](https://textual.textualize.io), [PySide6](https://doc.qt.io/qtforpython-6/) and [NiceGUI](https://nicegui.io)
