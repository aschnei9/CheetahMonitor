# cheetah-monitor

A watchdog for [Neuralynx Cheetah](https://neuralynx.com/) electrophysiology
recordings and an accompanying behaviour camera. Every few minutes it confirms
the recording is still being written and still looks like itself, and pushes an
alert to your phone when it isn't.

It exists because a recording can fail quietly — a headstage works loose, a
camera gets nudged, a disk stops accepting writes — and you find out hours
later when the session is already lost.

**No runtime dependencies.** Pure Python standard library, so it can go on an
acquisition machine without adding packages to maintain. `ffmpeg` is needed
only for the camera image checks, and is located at runtime.

## What it checks

### Recording (`.ncs`)

| Check | Fires when |
|---|---|
| Write stall | Newest record is older than `max_write_lag_s` |
| Slow growth | Files grew less than `min_growth_fraction` of expected since last check |
| Channel desync | One channel falls behind the others — catches a single board dropping out while the rest keep recording |
| Dead channel | Amplitude collapses to the quantisation floor, when that channel was alive at baseline |
| Amplitude drop / rise | Amplitude leaves the band derived from its own opening minutes |
| Saturation | Channel pins at the ADC rail when it previously did not |
| Line noise | 60 Hz content rises well above baseline — the classic floating-electrode signature |
| Timing gaps | More than `max_big_gaps` oversized inter-record gaps |
| Disconnect (railing) | A named channel sits at the ADC rail for most of the last five minutes |
| Cable break (mains) | A named channel's variance becomes mostly 60 Hz *and* its signal collapses |

### Camera

| Check | Fires when |
|---|---|
| Camera stalled | No new chunk file written for `max_chunk_age_min` |
| Missing pair | A finished chunk lacks its `.h264` or its `_sync_timestamp.csv` |
| Frame count / duration / rate | Outside the configured range |
| Dropped frames | Any inter-frame interval over `max_interval_ratio` × the median |
| Frame numbering | `frame_in_file` not a clean `0..n-1` run, or `frame_global` skipping |
| Chunk continuity | Frames lost across a chunk boundary |
| Clock drift | Sensor clock vs wall clock beyond `max_clock_drift_ms` |
| **Camera bumped** | Static scene shifted relative to session start |
| **Lens covered** | Brightness or contrast of the wall region collapses |

## Requirements

* Python 3.8+
* `ffmpeg` and `ffprobe` — only for the camera image checks. On Windows:
  `winget install Gyan.FFmpeg`. Found automatically on `PATH` or in the
  winget package folder; set `camera.ffmpeg` explicitly to override.
* A [Pushover](https://pushover.net) account (recommended) and/or an SMTP
  account for alert delivery.

## Install

```powershell
git clone <your-repo-url> cheetah-monitor
cd cheetah-monitor
copy config.example.json config.json
copy secrets.example.json secrets.json
```

Edit `config.json` (at minimum `data_root` and `camera.root`) and
`secrets.json` (alert credentials), then confirm everything resolves:

```powershell
.\cheetah-monitor.ps1 check
```

That prints the paths it will use, the ffmpeg it found, and every alert route,
without sending anything or touching state. Fix any line marked `**` before
going further.

Optionally `pip install -e .` to get a `cheetah-monitor` command on PATH;
otherwise use the launcher or `python -m cheetahmon`.

## Usage

```powershell
.\cheetah-monitor.ps1 check     # validate config, tools and alert routes
.\cheetah-monitor.ps1 status    # read the current recording now; send nothing
.\cheetah-monitor.ps1 once      # one full pass, sending any alerts
.\cheetah-monitor.ps1 run       # loop at the configured interval
.\cheetah-monitor.ps1 test      # send a test alert on every channel
.\cheetah-monitor.ps1 reset     # clear stored baselines and camera reference
```

`cheetah-monitor.cmd` is the same thing for `cmd.exe` and double-clicking.
Equivalent invocations:

```powershell
python -m cheetahmon status
cheetah-monitor status --config D:\rig2\config.json
```

`status` is the one to reach for day to day — it tells you whether the rig is
healthy right now without sending anything.

### Running it continuously

```powershell
powershell -ExecutionPolicy Bypass -File install_task.ps1
```

Registers a Scheduled Task running one check per interval as the current user,
only while logged on: no admin rights, no stored password. Remove with
`-Uninstall`, inspect with `-Status`.

### The window that appears

By default each run shows a console for a few seconds naming the tool and its
owner:

```
============================================================================
                      CheetahMonitor - Your Name
============================================================================
  CheetahMonitor by Your Name is active.
  It checks every 5 minutes that the Cheetah electrophysiology recording
  and the behaviour camera are still running correctly ...
  If you are not Your Name, please let them know if you are
  recording on this computer.
============================================================================
```

This is deliberate. On a shared acquisition machine an unexplained window
appearing every few minutes reasonably looks like something to worry about,
and a colleague who sees it should be able to tell what it is without asking
anyone. Edit the wording under `console_banner` in `config.json`; the task is
also registered with an author and description visible in Task Scheduler.

Install with `-Quiet` to show nothing at all.

Note that ffmpeg subprocesses are launched with `CREATE_NO_WINDOW`. Without
that they open their own console on every camera check — which is where an
unexplained flashing window comes from if you see one.

## Configuration

`config.json` holds everything except credentials; `secrets.json` holds only
credentials. Both are gitignored — commit the `.example.json` files instead.

Runtime files (`state.json`, `monitor.log`) live beside whichever `config.json`
is in use, so one checkout can serve several rigs:

```powershell
cheetah-monitor once --config D:\rig1\config.json
cheetah-monitor once --config D:\rig2\config.json
```

Config is found via `--config`, then `$CHEETAHMON_CONFIG`, then `./config.json`,
then beside the package. An explicitly named config that doesn't exist is an
error rather than a silent fallback.

### Alert channels

Pushover and email both run when configured, **in parallel rather than as a
fallback chain**. That is deliberate: a carrier email-to-SMS gateway fails
*silently* — the SMTP hop reports success while the carrier drops the text — so
there is no failure to fall back from. An alert counts as delivered if any
channel got through, and every channel that didn't is still recorded in
`monitor.log`, which is what keeps a quietly-dead route visible.

**Pushover** is the route to trust: delivery is a push to the app, so no
carrier filter sits in the path, and `priority: 1` bypasses the phone's quiet
hours — the point for a recording that dies overnight.

**Carrier email-to-SMS** is free but unreliable; carriers increasingly drop
these. Keep it only as a secondary route.

For Gmail, `smtp_password` must be a **16-character App Password**, not the
account password — Google rejects the normal one and simply drops the
connection, which looks like a network error rather than an auth failure.

## How the baselines work

### Recording

Ten short windows sampled across the first `baseline_minutes` of signal,
skipping `settle_seconds` while amplifiers settle, reduced to a **median**
amplitude per channel so one artefact window cannot poison the reference. The
baseline is stored and never recomputed for that session, anchoring the
comparison to the start of the recording.

Thresholds are **relative to each channel's own baseline**. On the rig this was
built for, channels run at 1000 µV and 50000 µV input ranges simultaneously and
amplitudes span 1.3 µV to 3100 µV, so a fixed microvolt threshold would mean
completely different things on different channels. The dead-channel floor is
expressed in AD units for the same reason.

Each channel's tolerance is the looser of a fixed ratio around its baseline and
the spread it actually showed while baselining. A channel that was steady gets
a tight band; one that was already swinging widens its own band rather than
paging every cycle.

### Channels that come online late

Not every source is live when Cheetah opens the files — a camera or other
downstream kit can come up seconds or minutes later, leaving a flat noise floor
at the head of the file. Each channel is scanned for a **sustained step up out
of a flat noise floor**, and its baseline is measured from that onset rather
than from file start. Baselines are captured per channel, so a source still
dark gets baselined on a later pass.

The pre-onset stretch must be genuinely flat for this to apply. A channel
already carrying signal that suddenly jumps — saturation, for instance — is
**not** treated as a late start, so the fault still alerts.

### Which camera folder

The video share holds one folder per animal, so the directory changes with the
subject. Point `camera.root` at the parent and leave `camera.subdir` as
`"auto"`: it watches whichever folder has been written to most recently,
preferring one active since the current recording started, so a previous
animal's folder cannot win merely by being the newest thing on the share. Set
`subdir` to a folder name to pin it. If `root` already points at a folder
containing video, that is used directly.

Changing animal invalidates the camera reference automatically, as does
starting a new recording session.

### Camera

Each finished chunk is decoded at low resolution, ~40 frames spread across it,
reduced to a per-pixel **median** — the static scene.

The animal is frequently asleep, and may not move for an entire chunk, so the
median does **not** reliably erase it. Anything that simply diffs frames would
fire every time the animal finally moves. Three things make this robust:

1. **A bump translates the whole scene coherently.** The detector estimates a
   global shift and only calls it a bump when a non-zero offset *explains* the
   difference. The animal moving changes one region and no shift explains it.
2. **Comparison is restricted to a mask** of the arena wall and rim, built from
   texture rather than brightness — on this rig the pale wall and the bedding
   sit at nearly the same grey level. Temporal stability then drops bedding the
   animal disturbs, and dark structures that move on their own (the animal's
   outline, a tether) are excluded while enough bright structure remains.
3. **Position is judged against session start; sudden change against the
   previous chunk.** Raw difference from session start grows all session as
   bedding is rearranged — measured 5.7 after an hour and 14.7 after ninety
   minutes on a healthy rig — so testing abrupt change against the reference
   would drift into a false alarm.
4. **The arena floor is excluded from the comparison.** Everything that
   legitimately changes lives inside the arena - bedding, the animal, the
   rotor, and the floor progressively exposed as bedding gets pushed aside.
   A slowly spreading patch of bare floor drags the alignment estimate with
   it: measured, the estimate wandered from (-1,-1) to (-6,+5) over an hour
   and raised repeated false alarms, while the camera had moved once. With
   the arena excluded the same chunks read (+0,+1) with a margin of 0.07-0.13.

   The arena is fitted from where the reference chunk showed motion, so it
   needs no hand-measured geometry and follows the cage if it is moved.
   Alignment then uses wall *and* rim together: edges alone leave too few
   pixels once the arena goes (79 on this rig), and the wall, though low in
   contrast, is large and only moves when the camera does.

   Note that `bump_margin` scales with the mask. On the lower-contrast wall
   the margins are ~3x smaller than on edges, so the threshold was
   recalibrated from 5.0 to 0.8 against injected shifts; both masks recover
   an applied shift exactly, only the margin scale differs.

5. **A bump is a step between consecutive chunks, not an offset from the
   session reference.** This is the single most important rule here. A bump
   is an *event*: the camera is nudged once and then sits at its new
   position. Measuring against the session reference turns one small nudge
   into an alert that repeats for the rest of the recording - measured, a
   single ~5 px nudge produced an alert every five minutes for an hour.
   Chunk-to-chunk, a healthy rig reads (0,0) or (0,1) all day and the nudge
   appeared exactly once.

6. **A translation moves every region equally, so require regional
   agreement.** The wall is low in texture and matching it is
   ill-conditioned: a single whole-mask estimate returns a confident-looking
   number that is really an average of unrelated local minima. On a camera
   that had *not* moved, independent tiles returned (-3,+6), (+6,-6),
   (-1,+6), (+1,+6) - no translation explains that. The shift is therefore
   estimated per tile and the median taken, with the fraction of agreeing
   tiles as a sanity floor. Magnitude is the discriminator (healthy
   consecutive pairs never exceed 1 px); agreement only guards against a
   pathological frame.

7. **A bump must be seen twice before it alerts.** The shift estimate itself
   wanders by a pixel or three late in a long session once enough masked
   bedding has moved — measured (0,−1) at 90 minutes and (−3,+3) at 135
   minutes on a camera that had not moved. A real bump holds its new position
   indefinitely; alignment noise lands somewhere different each time. Costs
   one cycle of delay.

The reference is anchored to the first camera chunk at or after the recording
session start, so a camera already knocked askew never becomes the definition
of normal.

Measured separation between real chunks and injected faults:

| | shift | diff | brightness | contrast |
|---|---|---|---|---|
| real consecutive chunks | (0,0) | 0.8–1.9 | ×1.00 | ×1.00 |
| 16 px bump (re-encoded video) | (−2,−1) exact | 27.3 | ×1.00 | ×1.53 |
| lens half covered | — | 37.6 | **×0.36** | ×2.68 |
| lens fully blocked | — | 14.0 | ×0.87 | **×0.00** |

A fully blocked lens barely changes brightness — only the contrast collapse
catches it. Across twelve injected faults (shifts to 20 px, rotations 2°–45°,
a 180° flip, occlusion) all twelve alert while the unchanged scene stays
silent.

## Is the rotor actually turning?

The rotor is a white bar sweeping the arena on a ~61 s cycle: 31 s driven,
30 s idle, alternating direction. Everything upstream can look perfectly
healthy while it is jammed -- the controller goes on commanding, the drive
signal goes on switching, CSC39 records a textbook square wave. Only the
video knows whether the bar moved.

So the test is a comparison, not a measurement: scene motion in an annulus
around the hub during the windows the rotor was **commanded** to spin,
against the windows it was commanded to rest.

```json
"camera": { "rotor": {
  "enabled": true, "log_subdir": "rotor_logs", "fallback_to_csc39": true,
  "sample_frames": 300, "width": 320, "height": 180,
  "inner_frac": 0.25, "outer_frac": 0.75,
  "edge_guard_s": 1.5, "min_samples_per_phase": 20,
  "min_ratio": 2.0, "confirmations": 2
}}
```

### Why a ratio

Two things make this workable in a cage full of other movement.

**The annulus.** The bar sweeps a band around the hub; the animal spends
most of its time at the wall and on the floor. Restricting to that band does
not exclude the animal, but it weights the measurement towards the rotor.

**The ratio.** Whatever else is moving contaminates the driven and idle
windows roughly equally, because they interleave on a one-minute cycle.
Dividing cancels most of it. An absolute motion threshold could not: it
would have to be low enough for a quiet cage, and would then read a busy one
as healthy no matter what the rotor did.

### Where the commanded windows come from

The rotor controller writes its own log (`rotor_logs/`), one row per
`spin_start` and `spin_end`, on an NTP-synced clock -- **the same clock the
camera stamps frames with**. So the command and the video need no conversion
to line up, and the acquisition PC's clock does not enter the comparison at
all. That log is the command; the video is the reality.

When the log is unavailable the windows are read from CSC39 instead, which
is the same command as the recording saw it. That path does carry a clock
conversion (Cheetah stamps local time, the camera true UTC), so it is tested
against the log rather than assumed: measured offset **-1.9 s**, where a
phase error would show as ~30 s.

### Measured

Across 22 chunks of two sessions where the rotor demonstrably spun (303 and
96 logged cycles, confirmed on video):

```
driven motion   4.9 - 8.7        idle motion   0.6 - 2.8
ratio           2.68 - 12.37     median ~8.6
```

There is no recorded example of a stuck rotor, so the positive control is
built by permutation: the chunk's own motion values with the labels
scrambled, which is exactly "the scene moved, but not in time with the
command". That null sits at median 1.03 with a tail to 5.03 across 110
shuffles. At `min_ratio` 2.0 no healthy chunk is misread, and a single
scrambled chunk is caught 83% of the time -- so two consecutive chunks miss
about 3% of the time, against a worst healthy chunk 1.34x clear of the
limit.

A phase inverted by half a cycle -- what `driven_edge` set the wrong way
round would look like -- reads 0.16 and is rejected outright.

### Occlusion

Occlusion is the expected condition, not the exception: the animal, bedding,
dirt on the lens, the tether. A chunk whose arena cannot be located, or
which has too few samples in either phase, is reported as **unjudgeable**
and **resets** the confirmation counter -- it is never quietly counted as
healthy, and never accumulates towards an alert. A verdict must repeat over
`confirmations` consecutive judgeable chunks, so an alert means roughly ten
minutes of the bar failing to move while being told to.

## Re-referencing mid-recording

Baselines come from the opening minutes of a recording, and the camera's
reference scene from its first chunk. That is right when a recording starts
clean. It is wrong when the opening was spent adjusting the rig: the
disturbance becomes the definition of normal, and every later check is
measured against it.

```
cheetah-monitor rebaseline              # re-reference from now
cheetah-monitor rebaseline --keep-camera
```

This never touches the recording. Cheetah is not involved at all -- the
monitor only ever opens its files shared for reading. What changes is the
watchdog's idea of normal.

`reset` is not a substitute. It clears the stored baselines, so the next
check simply reads the same opening minutes again and arrives at the same
answer. `rebaseline` instead **pins a start point**, recorded in Cheetah's
own timestamps read from the data rather than from this machine's wall clock
(the two use different conventions). From then on:

* baselines are taken from `baseline_minutes` of signal **after** that point,
  and the onset search is skipped -- a channel already running cannot come
  online, and searching would only find the original start again;
* the camera reference waits for a chunk that **started** after that point;
  one that merely finished after it still contains the disturbance;
* pending faults and the camera reference are cleared, so a half-confirmed
  alert from the disturbed stretch cannot fire afterwards.

Expect `baseline pending` and `deferring the reference scene` for a few
minutes while enough clean data accumulates. The pin belongs to the session
it was set in and is dropped when the next recording starts.

## Archiving finished sessions

With `archive.enabled`, a session is copied to `archive.dest_root` once it is
over — either closed cleanly, or stalled for `after_stall_minutes` (default
15, well past the stall alert) so that a recording which died is archived too.

Copying happens **only after the recording ends**; nothing touches the network
during acquisition. Measured here: ~80 MB/s to the share, so a 6.7 GB session
takes about 80 seconds and a 16 GB one about 3.5 minutes. The Scheduled Task
is registered with `IgnoreNew`, so a tick that lands mid-copy is skipped
rather than starting a second one.

Three properties matter more than speed:

* **Never overwrite.** An existing destination gets `_2`, `_3`, and so on. The
  chosen name is recorded in `state.json`, so a resumed copy continues into
  the same folder instead of creating a sibling.
* **Resumable.** A file already present at the right size is skipped, so an
  interrupted copy continues rather than restarting. Files are written to a
  `.cheetahmon-part` name and renamed on completion, so a half-written file
  can never be mistaken for a finished one.
* **Verified.** Names and sizes are compared against the source before the
  archive is called done, and a leftover `.part` file fails verification. A
  silent partial copy of the only record of an experiment is worse than an
  obvious failure, so a failed verify raises an alert and leaves the session
  marked unarchived.

The copy is recursive. A Cheetah session contains a `ConfigurationLog` folder
holding `CheetahLastConfiguration.cfg` — how the rig was set up — and a
top-level-only copy would silently leave that behind.

The original stays on the local disk; nothing is deleted automatically.

### Which channels get archived

`archive.channels` takes a list of channel names, or `"all"`. A list copies
only those `.ncs` files; `archive.include_paths` (default
`["ConfigurationLog"]`) adds anything else worth keeping.

This exists because the long-term archive holds what later analysis reads,
not everything the rig can write. On the rig this was built for a session is
69 files and ~15 GB, of which the archive keeps 5 files and ~3.9 GB - the
sync channel, the EMG channel, the stimulus channel, and the configuration
log that records how the rig was set up.

`verify` applies the same filter. Without that, every channel deliberately
left behind is reported missing - 65 spurious problems on a 69-file session.

## Evidence attached to alerts

Camera and recording faults go out as **separate alerts**, because each needs
different evidence and a message can carry one image.

**Camera alerts** carry `BEFORE | AFTER | difference ×4`: real colour frames
from the preceding and current chunk, plus the amplified difference of the
static frames the checks actually use. The difference panel settles the only
question that matters on receiving one — a bump lights up the whole frame
including the arena wall; an animal moving lights up one patch and leaves the
wall black.

**Recording alerts** carry a plot of channel amplitude over the last
`plot.span_minutes` (default 60), as a ratio to each channel's own baseline.
An alert saying "CSC34 at 33% of baseline" does not say whether it has been
there for forty minutes or one window, nor whether the other channels moved
with it. The plot answers both.

Design notes, since they are easy to undo by accident:

* **One axis, as a ratio.** The channels here span 1.3 µV to 3100 µV; raw
  microvolts on a shared axis would be unreadable, and a second y-scale is
  never the answer. At a ratio every healthy channel sits at 1.0 and the two
  alert thresholds are fixed horizontal lines.
* **Flagged channels get colour; everything else is grey context.** Twelve
  distinct hues would exceed the eight-slot categorical cap and be
  unreadable at phone size. The useful comparison is the channel that moved
  against the ones that did not, and grey-versus-colour shows it immediately.
  Every channel is still named in the legend with its baseline and current
  ratio, so identity never rests on colour.
* **`amplitude_exempt` channels are not plotted.** An episodic stim trace
  swings 0–2.6× by design and swamps the channels the alert is about.

Images go via Pushover's attachment API and are also attached to the email,
so they arrive through a Pushover email alias without an API token. Anything
over 2.5 MB is sent without the picture rather than failing.

Both are rendered with no plotting library: a raw RGB buffer handed to ffmpeg
for PNG encoding and text. Rendering costs ~0.1 s; the amplitude profile
behind it ~0.3 s for 12 channels over an hour.

## Channel roles

Most channels can only be judged against their own past — "amplitude changed
30%" and an argument about thresholds. A few carry signals whose expected
behaviour is known in advance, and those are checked against that spec
instead, which is both more sensitive and less arguable. Declare them in
`channel_roles`; a channel with a role is not amplitude-judged.

### `pulse_code`

A self-identifying sync code: one HIGH pulse of random duration once per
period, used to align video to ephys. Checks the rate, the duration range,
and that durations still *vary* — if the randomisation fails the code stops
being self-identifying and alignment quietly breaks while every other signal
still looks perfect.

```json
"CSC38": {"role": "pulse_code", "period_s": 10.0, "duration_range_s": [0.5, 2.5]}
```

Measured against the generator on two sessions: period lands on exactly
10.00 s and durations fall in 0.53–2.45 s, matching `pulse_period_s = 10.0`
and `pulse_duration_range_s = (0.5, 2.5)` in the Pi script.

Two implementation details that are easy to get wrong:

* **Detect edges, not levels.** The input is AC-coupled (0.1 Hz high-pass),
  so a held level decays rather than staying put. A peak-to-peak envelope
  collapses in the middle of a long pulse and splits one pulse into
  fragments — which inflated the count by a third before this was fixed.
* **Detect the polarity, don't assume it.** These inputs are recorded
  inverted (`-InputInverted True`). Pairing the wrong way measures the *gaps
  between* pulses rather than the pulses: 7.8–9.5 s instead of 0.5–2.5 s.
  Both pairings are measured and the one matching the spec is kept.

**What it does and does not catch.** The pulse thread is free-running: on the
rig this was built for it was emitting before the camera began recording and
kept emitting through a watchdog restart of video capture. So it is a
*liveness check on the camera process*, not on recording. It catches the
process dying or hanging — the failure that cost 1.6 h of video in an earlier
session, where pulses stopped entirely — and it catches it within one window
rather than waiting for a file that never arrives. It does not catch video
capture restarting while the process survives; the chunk-gap check covers
that.

### `duty_cycle`

A drive signal that alternates with a known period, such as a motor.

The drive reaches the recording **AC-coupled**, so the square wave survives
only as its edges: a step down drives the input hard negative for a few
seconds and decays back to zero, a step up does the mirror. The level
between edges carries nothing. The check therefore tracks *signed* rail
excursions, which recovers the square wave exactly -- an unsigned envelope
only sees "something happened" and ends up timing the decay instead of the
state, reporting periods that wander with the decay rather than the drive.

`driven_edge` says which edge begins the active phase, so the check can
report *which* phase the channel is in rather than just that it is
alternating. That mapping cannot be read from the trace: both phases sit
near zero between edges. It has to be established once against something
that knows the ground truth.

> For this rig: a **DOWN step (negative rail) starts the driven phase**, an
> UP step ends it. Established three ways that agree -- the rotor
> controller's own NTP-synced spin log, the asymmetry of the two phases
> (31.1 s driven against 30.0 s idle, with 303 driven phases against 303
> logged spins), and video motion in an annulus around the hub, which is
> 6.9x higher in the driven phase at the median. The phase asymmetry is what
> makes this safe: a pure correlation against video is ambiguous by exactly
> half a cycle, and the two candidate answers scored 3.58x and 3.71x -- a
> difference that is noise. Matching the *durations* needs no clock
> agreement at all. (Measured offset between the two clocks: 1.1 s.)

`max_phase_seconds` catches the drive signal stopping -- no transition for
far longer than a phase should last. That is a failure the controller
cannot report itself, because from its side it is still commanding.

## Disconnect and cable-break detection

Two failure modes get their own test, separate from the amplitude band,
because they have specific electrical signatures and because they must be
caught on channels the amplitude test cannot judge. CSC43 is episodic by
design, which exempts it from the band -- but not from being unplugged.

```json
"disconnect": {
  "enabled": true,
  "channels": ["CSC43"],
  "span_minutes": 5.0,
  "probe_seconds": 0.5,
  "spacing_seconds": 4.0,
  "min_probes": 8,
  "confirmations": 2,
  "rail":  {"enabled": true, "sustained_frac": 0.50, "immediate_frac": 0.65},
  "mains": {"enabled": true, "median_frac": 0.45, "immediate_frac": 0.70,
            "residual_drop": 0.0}
}
```

### Why a fan of probes rather than a window

Neither mode can be tested on one short window. Healthy CSC43 rails in
bursts: across ten labelled recordings there are 3,654 brief rail events,
mostly 0.25-10 s, and a one-minute window reaches 0.944 railed at the 99th
percentile with nothing wrong. Any instantaneous threshold low enough to
catch a fault fires constantly on good data.

What separates a healthy excursion from a fault is **duration**. So each
check spreads 75 half-second probes across the last five minutes and judges
the fan, not one window.

### The two tests

**Railing.** Mean `rail_frac` across the fan.

**Cable break.** Median `mains_frac` -- the share of variance at 60/120/180 Hz.

Each has two bars. A reading far past anything healthy (`immediate_frac`)
alerts on the first fan; a reading merely past `sustained_frac` waits for the
next check to agree. The fast path is what catches faults shorter than two
check cycles; the slow path keeps the lower bar honest.

The alert text carries the **residual** -- the non-mains part of the signal,
as a percentage of the channel's baseline. That is what tells a snapped lead
from a bad ground: both can put most of the variance into mains, but a break
leaves 11-63% of baseline behind where a ground problem leaves ~100%.

### Validation against labelled faults

Scored against ten bucket recordings with cable faults located by hand and
confirmed on video.
Four sessions carry sustained faults, six are clean; roughly 26 hours total.

| | result |
|---|---|
| False alarms | **0 of 310 clean five-minute fans** |
| Labelled events caught | 5 of 7 |
| Detection latency | 0.3, 4.2, 6.0, 8.0, 10.4, 11.9 min |
| In-fault fans flagged | 95 of 101 |

Separation on the clean data:

| | worst clean single fan | worst consecutive clean pair | sustained | immediate |
|---|---|---|---|---|
| rail mean | 0.479 | 0.395 | 0.50 | 0.65 |
| mains median | 0.305 | 0.300 | 0.45 | 0.70 |

The two misses are both in one session: a 372 s fault that is 56% railed,
and a 98 s one. Healthy CSC43 reaches 42-48% railed, so a 56% fault is
genuinely close to the noise -- catching it needs the immediate bar at 0.55,
which is only 1.3x the worst clean fan. A 98 s fault is below what a
five-minute occupancy test can see at all. Both are deliberate: with false
alarms at zero the temptation is to push the bars down, but these two faults
are the ones that would cost that.

> **Two things the labelled data corrected.**
>
> The mains test originally required the residual to fall below 25% of
> baseline, on the reasoning that a snapped lead means the physiology is
> gone. Real floating inputs sit at 37-63% of baseline, so that gate
> suppressed **every** genuine detection -- including two confirmed
> floating-input episodes reading 0.99 mains. The gate is off by default
> (`residual_drop: 0`) and the residual is reported instead of tested.
>
> Separately, a Goertzel reads one DFT bin, and that bin only sits on 60 Hz
> when the window spans a whole number of mains cycles. A 15872-sample probe
> put it at 60.48 Hz and scalloping loss lost 17% of the power, reading a
> pure sine as 0.83 of the variance. `signalstats` now truncates to whole
> cycles. Production `line_ratio` windows are 2 s = 64000 samples, already an
> exact multiple, so stored baselines are unaffected.

## Why it stays quiet

Two days of live running produced 23 alerts, nearly all false. What each one
taught is encoded below; these are the rules that keep the alerts worth
reading.

**A fault must persist.** Amplitude deviations are confirmed over
`amplitude_confirmations` (2) consecutive checks before alerting, and a camera
bump over two sightings at the same displacement. One channel honestly peaks
near twice its median a few times an hour - against a fixed ceiling that is a
guaranteed false alarm, and no threshold fixes it, because the distinguishing
feature is duration rather than size.

**A channel with no signal is never amplitude-judged.** Ratios are
meaningless below an absolute floor: one channel here sits at 1.9 uV of
noise, so 3 uV of ordinary drift reads as 270% and alerts about nothing.
Channels below `min_baseline_uv` are still watched for stalls and desync -
that coverage is free and catches a board dropping out - but their amplitude
is not judged.

**Channels driven in bursts are detected, not configured.** A channel that
alternates between silent and active cannot be judged against a single
baseline. The character window (`character.minutes`, 20) measures how often a
channel falls silent, how far its range spreads, and - crucially - how many
times it crosses between the two. Repeated crossings mean bursting; one
crossing means it died. Without the crossing count, a channel that failed
during the window would be classified "episodic" and silently excused.

Sample this window by *spacing*, not by point count. One channel here
alternates on a ~30 s cycle; sampling every 30 s aliased 74 real transitions
down to 2 and classified a bursting channel as steady.

**The character window must not widen the alert band.** Widening to the
extremes seen there swallows any fault that occurred during it - measured, a
dead channel, a drop to 14% and a rise to 1639% all fell inside the widened
band and stopped alerting. Persistence handles honest excursions instead.

**Normal events are not faults.** A camera gap over `restart_gap_s` is a
restart, not lost frames - its frame counter resets and the gap is enormous,
and reporting both is how a watchdog teaches people to ignore it. The chunk
before such a gap is short because recording stopped, so its length checks
are skipped. And a session seconds old has no data yet, so nothing is
reported until `session_grace_minutes` has passed.

**The camera reference waits for its own session.** If the camera has
produced nothing since the recording started, no reference is set. Falling
back to an older chunk measures today against yesterday's cage - which
happened, and quietly skewed every camera check for a morning.

## Alert behaviour

A new problem alerts immediately. One that persists repeats only every
`renotify_minutes` rather than every cycle. When it clears you get a short
recovery message. A session Cheetah closes cleanly is recognised via the
`-TimeClosed` header field, so ending a recording normally does **not** page
you.

## Tuning

If you get a false alarm, widen the relevant ratio in `config.json`, or add the
channel to `exclude_channels` (ignore entirely) or `amplitude_exempt` (keep
stall and desync checks, skip amplitude).

Some traces are episodic by nature and cannot be amplitude-checked at all. On
the original rig one channel ranged from 0.9 µV to 40,652 µV and saturated up
to 45% of samples within a single session; it lives in `amplitude_exempt`.

After changing `baseline_minutes` or `settle_seconds`, run `reset` to drop
stored baselines.

## Repository layout

```
cheetahmon/
  cli.py           command line
  core.py          check logic and alert state machine
  ncs.py           Neuralynx .ncs reader
  signalstats.py   amplitude, saturation, line noise, timing
  disconnect.py    railing and cable-break detection
  camera.py        chunk discovery and sync-timestamp QC
  videocheck.py    static-scene analysis
  notify.py        Pushover and SMTP delivery
  paths.py         config/runtime/ffmpeg resolution
config.example.json
secrets.example.json
install_task.ps1   Scheduled Task registration
cheetah-monitor.ps1 / .cmd   launchers
```

## Notes and limitations

* Written against Cheetah 6.4.2 / DigitalLynx SX, `.ncs` FileVersion 3.4,
  1044-byte records of 512 samples. Other configurations may differ.
* Cheetah timestamps are microseconds since the Unix epoch expressed in
  **local** time; the camera's `wall_time` in these files is **true UTC**. The
  code keeps them straight rather than converting one to match the other.
* Record timestamps come from the acquisition PC's clock. Slow drift is
  harmless because the write-lag check compares against that same clock, but a
  clock *stepped* mid-recording can produce one spurious stall or recovery
  message.
* The camera image checks read a full chunk over the network each cycle.
  Raise `decode_timeout_s` if that share is slow.

## License

Not yet chosen — add a `LICENSE` file before making the repository public.
