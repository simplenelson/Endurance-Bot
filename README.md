# EnduranceAgent

A Windows-hosted, evidence-informed running-coaching workflow:

```text
Windows Task Scheduler (hourly, 6 AM-8 PM Pacific)
    |
    v
Garmin activities + available recovery metrics
    |
    v
Workout analyst --> Adaptive coach
                         |
                         v
                Deterministic training guards
                         |
                         v
                Approved Intervals.icu plan
                         |
                         v
                Discord reports / phone notifications
```

An optional private Discord bot lets you ask questions, provide feedback, and
request an immediate review. The workflow runs on your own PC; GitHub hosting
is for the source code, not an always-on cloud service.

**Current scope:** running-focused coaching with optional easy cycling, not a
general triathlon planner. Run `init` to answer a short questionnaire and get a
conservative **5K, 10K, or half-marathon** program of **8-24 weeks** built around
your goal date, experience, weekly mileage, and a recent race result. Marathon
programs, triathlon, and non-Sunday race days are not supported. If you do not
run `init`, the project falls back to the original author's built-in program
(November 9, 2026 to January 24, 2027, ending in a half-marathon time trial),
which exists so the author's running setup keeps working unchanged.

> **Heads up:** without a `[program]` section in `config.toml`, `build-plan`
> produces *the author's* plan, not one for you. Run
> [`init`](#2-create-your-private-configuration) first. Generated plans are
> starting hypotheses, not medical advice, and need your review before approval.

**No credentials or real athlete configuration are required in Git.** Your
configuration, personal plan, Garmin sessions, and coaching database stay local.
The [configuration example](config.example.toml) uses fictional athlete values.

## How it works

1. **Collect evidence.** The runner uses
   [garmin-workouts-mcp](https://github.com/brunosantos/garmin-workouts-mcp)
   for activities, splits, weather, and HR zones. Supplemental `garminconnect`
   reads available sleep, HRV, readiness, daily stats, and training status
   using the same local Garmin session.
2. **Analyze workouts.** A tool-free [workout analyst](.github/agents/workout-analyst.agent.md)
   considers distance, duration, pace, HR, hills, weather, other sports, and
   accumulated fatigue. Missing evidence is reported, not invented.
3. **Adapt the plan.** A separate tool-free [coach](.github/agents/adaptive-coach.agent.md)
   receives the evidence, analysis, rolling trends, current plan, and active
   subjective feedback. Holding or reducing training is a valid outcome.
4. **Validate before writing.** Python checks proposed changes against approval,
   distance limits, recovery/taper rules, quality spacing, actual completed load,
   and protected calendar events. The agents cannot call APIs or upload workouts.
5. **Notify and remember.** Intervals receives validated workouts. Discord receives
   reports and a daily summary. Local SQLite records evidence, approvals, audit
   history, calendar ownership, pending updates, and notification delivery.

The initial activity-summary backfill covers up to two years; detailed/recovery
context defaults to 60 days. All detailed efforts in that rolling window, not
just the last ten, are available to both agents. Historical backfill does not generate an individual
AI report for every old workout. Each eligible recent Garmin activity is
automatically analyzed once by activity ID, including across runner restarts.
Later Garmin data refreshes do not trigger another workout report; explicit
questions and coaching reviews still use refreshed evidence. Evidence-protocol
corrections can invalidate old reports and regenerate eligible analyses.
An uneventful poll makes **no AI calls**; workout analyses, coaching
reviews, and explicit questions consume your Copilot allowance.
Recovery prompts use dated daily measurements/missing-data flags rather than
all raw device records; the full fetched recovery evidence remains local.

## Prerequisites

| Requirement | Purpose |
|---|---|
| Windows PC, awake and online | Runs polling and the optional Discord bot |
| Python 3.11+ | Application runtime; originally exercised on Python 3.12 |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Creates the environment and installs locked dependencies |
| [Git](https://git-scm.com/downloads/win) | Cloning and the pinned Garmin Git dependency |
| [GitHub Copilot CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli) and eligible account access | Runs both AI agents; must be available on PATH |
| Garmin Connect account | Activity data; some metrics require compatible devices |
| Intervals.icu account, athlete ID, and API key | Workout-calendar publishing |
| Private Discord channel and incoming webhook | Reports and phone notifications |
| Optional Discord application/bot | Two-way slash commands |

This version uses Copilot CLI, not an interchangeable AI API endpoint. There is
no guarantee of free AI usage. Garmin access uses unofficial endpoints and
long-lived sessions; Garmin changes, rate limits, or expired sessions can
interrupt operation.

The scheduling scripts require Windows **Pacific Time (US & Canada)**. Python
uses `America/Los_Angeles`, following daylight saving automatically. Changing
only the TOML timezone does not change the PowerShell scheduling/window guards.

## How your plan is built

`init` asks about you and writes a private `config.toml` with a `[program]`
section. `build-plan` then generates the plan from it. Nothing is guessed from
other sources, and every value is visible and editable in `config.toml`.

| You tell `init` | It is used for |
|---|---|
| Goal (5K, 10K, half) and race date (a Sunday) | The final self-paced race/time-trial workout and program length |
| Start date (a Monday) | Week 1; the program must be 8-24 whole weeks |
| Years running | One quality session per week if under a year, otherwise up to two |
| Average weekly miles, 6-month peak, longest recent run | Starting volume, weekly ceiling, and long-run ceiling |
| Days per week you can run (3-6) | Run days; refused if your mileage cannot realistically support them |
| Easy-only weeks needed first (0-3) | An initial recovery phase with no quality, e.g. after a race or injury |
| A recent maximal race or time trial | Quality pace bands (see below) |
| Age, max/resting HR, lactate-threshold HR, load model | Easy/recovery HR bands and the training-load metrics |

How the plan is shaped (all of it is checked by the same guards as the
author's plan before anything can be published):

- **Volume** starts at your recent weekly mileage and grows about 8% per week,
  never above your weekly ceiling (default: 110% of your recent peak).
- **Every fourth build week is a cutback** (about 80% of the previous build week),
  the **last two weeks are a taper**, and the race is on the final Sunday.
  Cutback and taper weeks are protected from automatic increases.
- **Sunday is the long run**; easy and recovery days are heart-rate based.
  Quality sessions are Wednesday and, for experienced runners, Friday, always at
  least 48 hours apart. Session size is capped relative to the week's mileage.
- **Quality paces** come from your race result: it is converted to a 5K-equivalent
  pace with Riegel's formula (exponent 1.06) and each workout type sits a fixed
  number of seconds per mile off that pace (see `PACE_OFFSETS` in
  [planner.py](endurance_agent/planner.py)). The bands are written to
  `[program.pace_bands]` in `config.toml`, so you can edit them. This is an estimate,
  not a measurement; the coach can only speed up targets within the
  [pace safeguards](#how-paces-adapt).
- **Warnings:** `init` cautions you if your mileage is low for the goal, your
  race result is more than 12 weeks old, or your timezone is not Pacific.

What is deliberately **not** generated: marathon programs, goal times, the
author's conditional half-marathon-effort long runs, and cycling. Treat the
result as a starting point and have a coach or experienced runner sanity-check
it, particularly if you are new to running, returning from injury, or have any
medical condition.

### Changing the program later

Before you publish, edit `[program]`, `[program.pace_bands]`, or `[limits]` in
`config.toml`, delete `training-plan.json`, and run `build-plan` again
(`build-plan` refuses to overwrite an existing draft). Any change to the plan or
configuration changes the approval hash, so you must review and approve again.

After publishing, the calendar and your local `state\` belong to that plan.
Changing the program then is not supported; use a fresh checkout and state
directory (and a separate Intervals calendar range) for a new program.

## Getting started

### 1. Clone and install

From your repository's GitHub page, copy its HTTPS clone URL:

```powershell
git clone https://github.com/simplenelson/Endurance-Bot.git EnduranceAgent
Set-Location .\EnduranceAgent
uv sync --locked
```

The folder is named `EnduranceAgent` to match the paths used elsewhere in this
guide; any folder name works.
An activated virtual environment is not required for the commands below.
If scripts are blocked, follow your machine/organization's PowerShell policy;
do not disable organization policy.

### 2. Create your private configuration

**Recommended: answer the setup questions.** From the project folder:

```powershell
.\.venv\Scripts\python.exe -m endurance_agent.app init
```

`init` asks about your goal, experience, current mileage, a recent race, and
heart rate, shows a week-by-week preview, and asks before writing `config.toml`.
It never overwrites an existing `config.toml`, and writes nothing if any answer
is invalid or unsupported. See [How your plan is built](#how-your-plan-is-built)
for what each answer controls.

For repeatable or scripted setup, copy
[examples/init-answers.json](examples/init-answers.json), edit it (the dates
must match your own goal; the race result must be in the past), and run:

```powershell
.\.venv\Scripts\python.exe -m endurance_agent.app init --answers .\my-answers.json
```

That file may also set the `weekly_miles` and `long_run_miles` ceilings. The
interactive prompts use computed defaults for those two; edit `[limits]` in
`config.toml` afterward to change them.

**Alternative (the author's built-in program):** copy the fictional example
without overwriting an existing configuration. With no `[program]` section this
generates the author's November 2026 to January 2027 plan.

```powershell
if (Test-Path .\config.toml) { throw 'Keep your existing config.toml; review it instead.' }
Copy-Item .\config.example.toml .\config.toml
```

Either way, review your local configuration before approving anything:

- Athlete information, lactate-threshold HR, and performance evidence.
- Mileage/session limits, optional cycling, and workout start time.
- Evidence lookback, notification quiet hours, and model selection.
- `copilot_command` if the scheduled task needs an absolute CLI path.

Optional overrides belong in local, ignored `config.local.toml`. Nested tables
override corresponding keys. Do not put credentials in either configuration
file. The example is not an assessment of your fitness or a safe prescription.

**Important:** the coach can adapt quality targets after publication only within
the [pace safeguards](#how-paces-adapt). Changing configuration after approval
requires renewed approval.

### 3. Authenticate Copilot and Garmin

```powershell
copilot login
.\.venv\Scripts\garmin-mcp-auth.exe
.\.venv\Scripts\garmin-mcp-auth.exe --verify
```

Complete Garmin login/MFA interactively on your PC. Never paste passwords or
session tokens into chat, source code, issues, or GitHub.
Garmin sessions normally live in `~\.garminconnect`; `GARMINTOKENS` can override
the directory. Protect that directory and any backups. Merely having a token
directory does not prove that the session is valid.
An MCP process/connection message does not by itself mean tokens expired.
The app preserves its own schema/tool errors even when MCP wraps them in an
exception group. Strength activities may legitimately omit distance; missing
distance is not converted to zero or treated as an authentication failure.

### 4. Configure Intervals and Discord notifications

1. In Intervals.icu settings, obtain your athlete ID and API key.
2. In your private Discord channel, open **Edit Channel -> Integrations ->
   Webhooks**, create a webhook, and use **Copy Webhook URL**.
3. Run:

```powershell
.\scripts\Set-Secrets.ps1
.\scripts\Run-Coach.ps1 -Command doctor
.\scripts\Run-Coach.ps1 -Command test-notification
```

The setup script uses hidden input for Intervals credentials. For the webhook,
press Enter at its prompt to read the clipboard without displaying the URL;
manual hidden entry is also available. Saved Intervals credentials are preserved
unless you choose to replace them.

Secrets are Windows DPAPI-encrypted outside the checkout at
`%LOCALAPPDATA%\EnduranceAgent\secrets.xml`. Use the same Windows account/computer
for setup and execution. This encryption does not protect Garmin's own sessions.
`doctor` checks local configuration, not successful remote authentication.
Confirm the notification in Discord and on your phone; enable channel push
notifications and check Focus/Do Not Disturb settings.

### 5. Generate and review an unpublished draft

**Check first:** `doctor` prints which program is active. If it says "built-in
author program", you have not run `init` and the draft below will be the
author's plan, not yours.

```powershell
.\scripts\Run-Coach.ps1 -Command doctor
```

For a fresh checkout without a plan:

```powershell
.\.venv\Scripts\python.exe -m endurance_agent.app build-plan
.\scripts\Run-Coach.ps1 -Command plan
```

`build-plan` creates local, ignored `training-plan.json` from your `[program]`
(or the built-in program if none) and refuses to overwrite an existing file.
`plan` validates it and prints weekly totals plus the approval SHA256; it does
not generate a Markdown plan.
Inspect the JSON and the actual rendered prescriptions before approving.
For a description preview without publishing:

```powershell
.\.venv\Scripts\python.exe -c "from endurance_agent.app import ROOT,load_config,read_plan; c=load_config(ROOT); print('\n'.join(w.day+' '+w.template+'\n'+w.payload(c)['description'] for w in read_plan(ROOT,c)[1] if w.template!='rest'))"
```

During the daytime polling window, fetch evidence and check local state:

```powershell
.\scripts\Run-Coach.ps1 -Command poll
.\scripts\Run-Coach.ps1 -Command status
```

An unapproved poll can read, analyze, notify, and store draft recommendations,
but **cannot upload workouts**. First backfill can take longer. Generated and
built-in paces are provisional; review them before approving.

### 6. Explicitly approve, then publish

**These commands authorize real calendar writes. Run them only after review.**
Use the exact SHA256 printed by `plan` for the configuration and draft you
reviewed:

```powershell
.\scripts\Run-Coach.ps1 -Command approve-plan -PlanHash '<reviewed SHA256>'
.\scripts\Run-Coach.ps1 -Command publish
```

Approval alone uploads nothing. `publish` synchronizes the future plan and
enables subsequent guarded automatic updates. Approval is local; it is not
inherited from another checkout or a draft's `status` label.

Verify workout distances and structured targets in Intervals and on your Garmin
watch. Running HR steps encode BPM endpoints as precise **percentages of LTHR**,
not maximum HR; Intervals ignores literal BPM step syntax. Align your Intervals
running LTHR with your reviewed local configuration yourself. This setup does
not automatically change your Intervals LTHR or Garmin watch zones. Cycling
targets are percentages of FTP.

**Built-in author program only:** the December 27 and January 10 long-run exceptions contain optional
HM-effort blocks, not numeric goal-pace targets. They count toward the two-quality-day
limit and replace Friday quality; weekly mileage is unchanged. Default to an
entirely easy run without a supporting near-date recovery review. January's
larger dose also needs evidence of tolerating December's blocks and recovery.
The untargeted work steps on a watch are not clearance to perform them.
These exceptions and their recovery conditions are defined in
[training.py](endurance_agent/training.py); the author's own rationale lives in a
private, ignored `TRAINING-PLAN.md`. Ordinary long runs remain HR-based; these exceptions cannot be moved automatically
to other dates or assigned pace offsets.

### 7. Enable hourly polling

After a successful manual poll, notification test, and calendar review:

```powershell
.\scripts\Register-Schedule.ps1 -LoggedInOnly
Get-ScheduledTaskInfo -TaskName 'EnduranceAgent-Hourly'
```

- Runs hourly **6 AM through 8 PM Pacific, inclusive**: 15 daily triggers.
- The 8 PM poll includes the daily summary; no overnight catch-up runs.
- The PowerShell poll runner also skips outside that daytime window.
- Nonurgent notifications wait during **10 PM-7 AM** quiet hours; the 6 AM poll
  can therefore queue a report until 7 AM. Urgent failures/cancellations may bypass.
- Signed-in operation works with a locked screen, but not after sign-out,
  sleep, shutdown, or loss of internet.
- Registration refuses to silently replace an existing task.
- Overlapping runs are blocked; scheduled polls have a 50-minute execution limit.

Omitting `-LoggedInOnly` offers logged-out execution using the same Windows
account's password, not a Windows Hello PIN. That mode needs separate live
validation on your computer. Never share that password.

## Optional: talk to the coach on Discord

Follow the [private bot setup guide](DISCORD-BOT.md) to create/invite a Discord
application, save its separate token and server/channel/user allowlist, and
register the always-on bot task.

| Command | Behavior | AI calls |
|---|---|---|
| `/ask` | Question the coach or analyst using cached evidence; no workout writes | One |
| `/feedback` | Save categorized feedback, default seven-day expiry | None |
| `/feedback_list` | List active feedback | None |
| `/forget_feedback` | Remove feedback; does not undo prior changes | None |
| `/review` | Refresh evidence and request a guarded review of the approved published plan | Coach plus any new analyses |
| `/status` | Local state, evidence freshness, and error information | None |
| `/metrics` | Numeric load-model fitness/fatigue/form, recent workout load, and Garmin recovery | None |
| `/prediction` | Dated race-equivalent 5K, 10K, and half-marathon estimates | None |

Explicit commands can be answered overnight while the PC/bot is online; this
does not enable overnight automatic polling. Feedback is available to subsequent
reviews, not an immediate calendar edit. Active fatigue/soreness/illness feedback
blocks automatic progression. Waiting for commands uses no AI tokens.
Reports and successful AI replies also include a
[curated reaction GIF](DISCORD-BOT.md#reaction-gifs) for fun; scientific text and
safety guidance stay unchanged. No GIF API key or extra AI call is needed.

### Report style and US units

Workout analysis, coaching decisions, `/ask`, `/review`, and the daily briefing
use clear headings, short paragraphs, and bulleted evidence/reasoning. Analyst
observations and limitations are shown separately; coach reports explain why a
decision was made. Applied changes remain distinct from draft recommendations
and question-only replies.

User-facing feedback uses **Fahrenheit** (including feels-like temperature),
**mph** wind, **miles**, **min/mi** pace, and **feet** of elevation.
The pinned Garmin MCP incorrectly names its raw weather values
`temperature_celsius`, `apparent_temperature_celsius`, and `wind_speed_mps`
without converting Garmin's Fahrenheit/mph values. A compatibility adapter
corrects those labels **without converting the numbers again**: 63 F stays
63 F, not 145.4 F. Weather source/unit provenance is retained, and invalid or
out-of-range measurements are rejected, never used to guess a different unit.
Genuinely Celsius-labeled evidence from other inputs still converts normally.
Distance/elevation display conversions, load calculations, HR targets, and
workout prescriptions are unchanged.
Unknown units and missing measurements are not guessed. Longer Discord reports
split at paragraph, line, or word boundaries where possible without dropping
scientific detail; the decorative GIF remains on the final message only.
Previously posted Discord messages are not edited retroactively. A versioned
cache migration repairs stored weather labels and supersedes old AI reports,
conversation context, and queued analysis/daily/draft prose so incorrect weather
is not reused. Approval and calendar prescriptions remain intact.

GIFs rotate across a six-image curated pool, sharing persistent history between
webhook reports and bot replies. A new selection cannot reuse any of the last
four selected GIFs, including across restarts. Caution replies exclude the
celebration reaction. Each queued report/interaction keeps its selected GIF for
retries or duplicate delivery; a retry is not counted as a new report.

## Training metrics and race estimates

The agents interpret **deterministic Python calculations**, not invented scores.
Use `/metrics` or `/prediction`; both read cached evidence and show its last
refresh time. The 8 PM summary also includes the metrics and race estimates.
Missing measurements remain unavailable rather than becoming good recovery.

### Load, fitness, fatigue, and form

Configure `[metrics].trimp_model` explicitly:

- `male`: published Banister coefficients `a=0.64`, `b=1.92`.
- `female`: published coefficients `a=0.86`, `b=1.67`.
- `hrr_minutes`: sex-independent HR-reserve-minutes proxy, **not Banister TRIMP**.
  This is the fictional example's default; no coefficient is inferred.

For duration in minutes and `r=(HR-restingHR)/(maxHR-restingHR)`, the TRIMP
estimate is `minutes * r * a * exp(b*r)`. The proxy is `minutes * r`.
Complete valid lap-average HR/duration coverage is used when available; otherwise
the whole-activity average is used and labeled. Neither is equivalent to
integrating a complete HR time series, especially for intervals.

Daily load includes all recorded sports with usable HR/duration. Garmin's
reported training load/effect is shown separately and is **never added to TRIMP**.
Fitness (CTL) and fatigue (ATL) use exponential filters with **42-day and 7-day
time constants**, respectively:

```text
alpha = 1 - exp(-1 / time_constant_days)
today_score = yesterday_score + alpha * (today_load - yesterday_score)
form (TSB) = yesterday_CTL - yesterday_ATL
```

These are absolute load-model scores, **not measured VO2max, physiological fatigue,
medical clearance, or injury probabilities**. They are not percentages of an
all-time maximum and will not match Runalyze. No score threshold independently
authorizes progression. The separate rolling coaching review is **60 days**;
changing that window does not change the model time constants.

All cached activity history initializes the filters from zero. Fewer than 126
days is flagged as incomplete warm-up. Activities with missing/invalid HR or
duration are excluded and counted; scores with missing loads are partial.
Days without activities can only be treated as rest if Garmin synchronization
is complete. Max/resting HR estimates and sensor artifacts affect every result.
Changing coefficients or HR settings recalculates the entire model; do not
interpret a resulting score jump as a fitness gain.

Garmin resting HR, nightly/weekly HRV, sleep duration, readiness, and estimated
running VO2max are shown when their supported fields are available, with dates
and data age. Recovery values include a prior-28-day mean and observation count
where applicable, not an invented normal range. Garmin's VO2max is a device
estimate, not a laboratory measurement.

### Race projections

Add **dated, measured maximal race/time-trial results** to
`[metrics].race_results` in your private configuration. Each entry contains
`day`, `distance_meters`, and `seconds`. Remove the fictional example result.
The latest nonfuture result supplies the baseline:

```text
predicted_seconds = baseline_seconds * (target_distance / baseline_distance)^1.06
```

The output includes 5K, 10K, and half-marathon equivalences, baseline age, and
an exponent sensitivity of **1.04-1.10**, which is **not a confidence interval**.
Results at least 60 days old are explicitly marked stale for current fitness.
This assumes comparable maximal effort, terrain, weather, and distance-specific
endurance; it is not a forecast of improvement or a promise for the goal date.
Easy runs and Garmin projected times are not silently promoted to maximal-effort
evidence. Update measured race evidence manually and review approval implications.
Marathon projection is deliberately omitted because simple Riegel extrapolation
can substantially overestimate recreational runners' marathon performance.

## Safety, ownership, and failure behavior

- Configurable ceilings cover weekly mileage, running days, weekday/quality
  distance, long-run distance, quality frequency, and separation. No planned
  running doubles. Completed Garmin mileage counts toward remaining weekly load.
- The program protects its initial recovery phase, deloads/cutbacks, taper, Sunday
  long runs, and the final race or time trial. Upcoming 24-hour changes are limited to same-day
  reductions/cancellations. Automatic per-workout increases are capped.
- Progression requires recent running evidence, no recent analyst caution, and
  sufficient recent HRV/sleep coverage. This is a conservative automation
  policy, not physiological clearance or an injury-prevention guarantee.
- Only workflow-owned events are managed, using stable `external_id` values,
  bulk upsert, and exact event-ID writes. There are no calendar-wipe operations.
- Manual moves/edits/deletions protect workouts from later overwrites.
  Unknown prescriptions, unrelated future running load, or duplicate managed
  events pause writes rather than guessing. Resolve conflicts manually.
- Invalid/timed-out AI output or an invalid proposal is rejected. External
  writes cannot be rolled back atomically across services; persisted intent
  supports retry/reconciliation after interruption.
- Discord delivery is at-least-once; network uncertainty can produce duplicates.
  Queued alerts cannot reach you while the PC, network, or webhook is unavailable.
- Automatic LTHR changes or unrestricted pace-band recalibration are not supported.
  Pain, illness, and medical clearance cannot be inferred from silence or scores.

## How paces adapt

The coach can **hold, slow, or speed up quality-workout targets** as individual
performance changes. This is not a mandatory weekly progression.

- Quality workouts carry `pace_offset_seconds`, relative to their recipe's
  approved baseline. Negative means faster, positive slower, zero baseline.
  Both ends of the band shift equally; repetition distances and HR-based
  warm-up/recovery/cool-down do not change just because the pace changes.
- For example, a 7:50-8:05/mi baseline with offset `-10` becomes 7:40-7:55/mi.
  Holding an already adjusted target means preserving its existing offset.
- Faster changes are limited to **10 sec/mile per workout per revision**, with
  **one faster revision per family every seven days**. Tempo and interval
  families have separate clocks. Eligible future sessions of a family should
  be adjusted together rather than ratcheted on each hourly poll.
- A faster proposal must cite at least two detailed Garmin running activities,
  on distinct days within 28 days, with measured HR, distance, and duration.
  Subsequent advances also need a new supporting effort after the last revision.
  The coach must explain comparable effort/session evidence and account for
  weather, terrain, fatigue, repetitions, rest, and sensor limitations.
- These source/coverage checks do **not** mathematically prove fitness improved.
  The model must assess comparability; missing/confounded evidence favors
  holding or slowing. One fast run or a projected race time is insufficient.
- Existing progression/recovery/caution guards still apply. No faster targets
  during recovery, deload, or taper; no speeding up the next 24 hours, protected
  events, or protected future deload/taper sessions. Pace and mileage cannot
  both increase in the same workout revision.
- Slowing and holding do not require the faster-pace cooldown or progression
  clearance. The coach can instead choose easy/rest when quality is unsuitable.
- **Easy/recovery/long runs stay HR-based.** Their natural pace can improve at
  the same HR without imposing a faster pace target. LTHR remains unchanged,
  and the final time trial remains self-paced.
  Easy steps run from 10 bpm below 85% of your configured LTHR up to 89%;
  recovery runs from 75% to 84.9%. At an LTHR of 160 bpm that is **126-142 bpm**
  easy and **120-135 bpm** recovery. Neither lower bound is a minimum effort.
  Use sustained HR and breathing/effort, not constant corrections for brief spikes.
  Changed prescriptions require renewed approval before publication.

### Holding volume and reviewing missed miles

Missing evidence and analyst caution block automatic increases but do not alone
justify cuts to existing easy mileage. The coach should cite specific adverse
recovery/tolerance evidence or a validated calendar/load conflict for volume cuts.
Unsupported quality can become easy at the same mileage when appropriate.

Reviews receive the original baseline plan, the active plan, and the last coaching
decision so previous cuts need not become permanent new baselines or justify a
daily ratchet downward. Gradual easy-mile restoration and same-week redistribution
of missed easy miles require supporting repeated running/recovery evidence and
the existing progression gate. Neither is mandatory or automatic.
All caps, the per-workout increase limit, protected edits, the next-24-hour freeze,
rest/quality spacing, recovery, deload, and taper remain in force. Completed miles
plus remaining planned miles count toward limits. No missed intensity or mileage
debt is carried into later weeks. This policy does not restore previously cut
workouts by itself; a guarded review must justify any actual change.

Completed, activity-paired copies of a recipe can share its external ID with a
future workout. Sync preserves unmapped completed copies without confusing them
with the mapped future prescription. Duplicate future or unpaired events still
block writes until resolved; completed and manually protected events are never
deleted to resolve a duplicate.

Validated pace targets are persisted in the active local plan, published to
Intervals, and included in Discord change reports and upcoming-workout summaries.
The original draft is a baseline, not a live view of all adaptations. Pending
calendar intent and the pace-review timestamp are saved together before writes;
retries do not spend another pace step. Draft recommendations do not spend the
live pace budget. Larger faster jumps require human review rather than bypassing
the automatic cap. These caps are conservative engineering policy, not validated
physiological improvement rates.

## Privacy and GitHub publication

The [ignore rules](.gitignore) exclude personal configurations/plans, virtual
environments, SQLite state, logs/backups, common Garmin session files, secret
exports, and raw activity files. The legacy personal importer is also excluded.
Keep these exclusions when publishing or forking.

| Publish | Keep private / out of Git |
|---|---|
| Application source, agent definitions, tests, scripts | `config.toml`, `config.local.toml` |
| This README, bot guide, fictional `config.example.toml` | `training-plan.json`, personal `TRAINING-PLAN.md` |
| `pyproject.toml`, `uv.lock`, ignore rules | `state\`, activity history, feedback, audits, logs |
| | Garmin tokens, `.env` files, DPAPI exports, API keys, bot tokens, webhook URLs |

Selected sanitized health evidence goes to your Copilot service, and reports
go to Discord. Raw GPS/account identifiers and Garmin free text are filtered;
configured credential variables are removed from AI subprocess environments.
This is not a guarantee that every sensitive value can be detected. Private
channels, Windows account security, provider retention, and backups still matter.

Before your first commit:

```powershell
git status --short --untracked-files=all
git add --dry-run .
# After inspecting the candidate files and performing a secret scan:
git add .
git diff --cached --name-only
git diff --cached
```

Review the staged diff **locally**, never by posting it with credentials in chat.
Use a secret scanner and enable GitHub secret scanning/push protection where
available. Ignore rules are not a secret scanner: they do not detect hard-coded
keys, remove already tracked files/history, or protect files added with `-f`.
Do not upload an unfiltered ZIP or filesystem backup of this working folder.
If credentials were ever committed, rotate/revoke them and address repository
history; merely deleting the current file is not enough.

Do not run two installations against the same athlete calendar. Preserve a
private backup of local state; deleting it loses approval, ownership, and retry
history. Do not use the Git repository as your health-data backup.

## Operations and troubleshooting

```powershell
.\scripts\Run-Coach.ps1 -Command doctor
.\scripts\Run-Coach.ps1 -Command status
Get-ScheduledTask -TaskName 'EnduranceAgent-Hourly'
Get-ScheduledTaskInfo -TaskName 'EnduranceAgent-Hourly'

# Disables future automatic polls; does not stop the separate Discord bot.
Disable-ScheduledTask -TaskName 'EnduranceAgent-Hourly'
Enable-ScheduledTask -TaskName 'EnduranceAgent-Hourly'
```

| Symptom | Check |
|---|---|
| Discord webhook 404 | Re-copy the full webhook URL and re-run secret setup; do not type a long URL manually |
| Intervals 403 | API key permissions and whether the athlete ID belongs to that key |
| Garmin authentication failure | Re-run interactive Garmin authentication and verification |
| No poll while PC is off/asleep/signed out | Task execution conditions; there is no remote fallback |
| No report at 6 AM | Nonurgent reports may be queued until quiet hours end at 7 AM |
| Invalid agent JSON / timeout | Copilot login/version, model availability, and surfaced local error; do not bypass validation |
| Approval mismatch | Review the changed configuration/prescriptions and explicitly approve the new hash |
| Calendar conflict | Inspect manual/protected or unrelated workouts; do not erase local state to bypass it |

Copilot responses use strict JSONL completion/final-message validation. Complete
prompts are passed through stdin **without `-p`**, because the CLI version used
for this project ignored piped evidence when `-p` was also supplied. Keep this
transport behavior when modifying the integration; valid JSON alone does not
prove that a model received the evidence.

## Development

```powershell
uv sync --locked
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests cover plan totals/rendered distances, limits, recovery/freeze behavior,
approval, actual-plus-planned load, manual calendar protection, retries,
notification persistence/quiet hours, agent output/evidence contracts, privacy,
adaptive paces/evidence/cooldowns/retries, bot command authorization/feedback,
and the guided setup and generated plans (a golden check keeps the original
author's plan byte-for-byte unchanged, so existing approvals stay valid).
They do not prove live Garmin/API access,
Intervals parsing, watch sync, or phone delivery; verify those separately.

| Location | Responsibility |
|---|---|
| [app.py](endurance_agent/app.py) | CLI, evidence context, orchestration, approval |
| [program.py](endurance_agent/program.py) | Program definition: dates, pace bands, guard windows; the built-in author program |
| [planner.py](endurance_agent/planner.py) | Conservative plan generator for configured programs |
| [onboarding.py](endurance_agent/onboarding.py) | `init` questionnaire and `config.toml` writer |
| [training.py](endurance_agent/training.py) | Recipes, rendering, validation, the built-in plan |
| [integrations.py](endurance_agent/integrations.py) | Garmin, Intervals, Discord webhook, Copilot |
| [calendar.py](endurance_agent/calendar.py) | Calendar ownership, protection, reconciliation |
| [storage.py](endurance_agent/storage.py) | SQLite state, audit, outbox, locking |
| [discord_bot.py](endurance_agent/discord_bot.py) | Private slash commands |
| [metrics.py](endurance_agent/metrics.py) | Deterministic load/recovery metrics and race equivalences |
| [scripts](scripts/) | Windows secret setup and scheduling |
| [agents](.github/agents/) | Tool-free analyst and coach instructions |
| [tests](tests/) | Offline regression tests |

## Scientific basis and limitations

- [Seiler 2010](https://doi.org/10.1123/ijspp.5.3.276): predominantly low-intensity
  endurance training; elite evidence does not establish an exact recreational ratio.
- [Bosquet et al. 2007](https://doi.org/10.1249/mss.0b013e31806010e0): tapering
  evidence across endurance sports, not a unique half-marathon prescription.
- [Bellenger et al. 2016](https://doi.org/10.1007/s40279-016-0484-2): autonomic HR
  measures require context; they do not diagnose injury or provide clearance.
- [Buist et al. 2008](https://doi.org/10.1177/0363546507307505): a graded novice
  program did not establish the universal 10%-rule as injury prevention.
- [Friel LTHR zone convention](https://www.trainingpeaks.com/learn/articles/joe-friel-s-quick-guide-to-setting-zones/):
  a coaching convention, not a laboratory-measured LT1 boundary.
- [Runalyze TRIMP](https://runalyze.com/glossary/trimp),
  [CTL](https://runalyze.com/glossary/ctl), and [ATL](https://runalyze.com/glossary/atl):
  background and references for HR-based load and fitness/fatigue modeling.
  Our lap/average-HR model and absolute scores are not Runalyze's implementation.
- [Performance Manager background](https://www.trainingpeaks.com/learn/articles/the-science-of-the-performance-manager/):
  impulse-response modeling and its limitations; fixed load filters are not an
  individually fitted physiological performance model.
- [Vickers and Vertosick 2016](https://doi.org/10.1186/s13102-016-0052-y):
  recreational-runner race prediction; Riegel was better calibrated up to the
  half-marathon than for marathon extrapolation. This does not validate our
  chosen sensitivity band as a statistical interval.

Specific mileage, dates, recipes, provisional paces, and evidence-coverage
thresholds are transparent coaching/engineering judgments, not scientifically
guaranteed safe prescriptions. No model or wearable replaces medical advice.

## License

Released under the [MIT License](LICENSE). This is hobby software, not medical
advice, and comes with no warranty.
