# Private Discord running coach

The existing webhook sends reports. This additional bot receives **slash
commands**; ordinary channel messages, DMs, other accounts, and other channels
are not processed. The bot can answer your explicit commands at any time while
your PC and bot are online. Automatic polling remains **6 AM-8 PM Pacific**.

## 1. Create your bot

1. Open [Discord Developer Portal](https://discord.com/developers/applications).
2. Select **New Application**, name it, then open its **Bot** page.
3. Create/reset its **bot token**. This is different from the webhook URL,
   application ID, public key, and client secret. Never paste the token in chat.
4. Do **not** enable Message Content, Server Members, or Presence intents.
   The implementation only needs interactions and requests no privileged intents.
5. On the installation or OAuth2 URL Generator page, configure **Guild Install**
   with scopes **bot** and **applications.commands**.
6. Grant **View Channels** and **Send Messages** only. Administrator is unnecessary.
7. Open the generated invite URL and add the bot to your private server. You need
   permission to manage/install apps on that server.
8. Give the bot access to your private coaching channel. Ensure other members
   cannot view sensitive coaching feedback. The application cannot establish
   that a channel is private for you; check its Discord permissions.

## 2. Copy your three IDs

In Discord, enable **User Settings -> Advanced -> Developer Mode**:

- Right-click the server -> **Copy Server ID** (guild ID).
- Right-click the private coaching text channel -> **Copy Channel ID**.
- Right-click **your own user profile** -> **Copy User ID**, not the bot's ID.

All three must match for any command to be accepted. Commands are registered
only in your chosen server, but the runtime also checks the exact user/channel.
Replies are ephemeral (visible only to the requesting user); mentions are disabled.

## 3. Save configuration locally

In PowerShell:

```powershell
Set-Location 'C:\path\to\EnduranceAgent'
.\scripts\Set-BotSecrets.ps1
```

At the token prompt, copy the bot token from the Developer Portal, then press
Enter to read your clipboard without displaying it. The script asks for the
three numeric IDs afterward; IDs are not credentials and can be pasted normally.
The clipboard is cleared if it still contains the token after saving.

The token and allowlist are saved using Windows DPAPI in
`%LOCALAPPDATA%\EnduranceAgent\bot-secrets.xml`. This does not replace existing
webhook/Intervals credentials. Use the same Windows account that runs the coach.
Keep tokens/backups private. If exposed, reset the token and re-run setup.

Validate local configuration without connecting:

```powershell
.\scripts\Run-DiscordBot.ps1 -Check
```

## 4. Start and keep it running

```powershell
.\scripts\Register-DiscordBot.ps1
```

This registers **EnduranceAgent-DiscordBot**, starts it immediately, checks for a
fresh connection-ready marker, and starts it again when you next sign in.
It is a separate task from daytime polling. Locked screen is fine; signing out,
sleeping, losing internet, or switching off the PC prevents replies.
The bot task uses a windowless Windows Script Host launcher so Windows Terminal
does not open a persistent window. No terminal needs to remain visible.
Use Task Scheduler, the log files, or `/status` to check it. Hourly
polling is separate and its console visibility is unchanged.
Windows Script Host must be allowed by your machine/organization; do not bypass
policy if it is disabled.

The bot reconnects after transient Discord network failures. The scheduled task
retries a failed process up to three times, one minute apart. A bad token or
permissions problem needs a local fix, not endless retries.

Check:

```powershell
Get-ScheduledTask -TaskName 'EnduranceAgent-DiscordBot'
Get-ScheduledTaskInfo -TaskName 'EnduranceAgent-DiscordBot'
Get-Content .\state\discord-bot.log -Tail 30
Get-Content .\state\discord-bot-errors.log -Tail 30
```

For a healthy long-running task, state **Running** is expected. Its
`LastTaskResult` may show the Windows "currently running" status rather than 0.
Try `/status` in the configured channel to verify an actual command round trip.
The readiness marker proves a connection at its timestamp, not perpetual health.
Standard output and diagnostics use separate logs; the previous startup's files
are kept with a `.previous` suffix. Garmin diagnostic output on stderr is not
itself a fatal bot failure.
The scheduled launcher is monitored so stopping its task also terminates the
bot child rather than leaving an orphan holding the workflow's bot lock.

## Reaction GIFs

Workout analyses, coaching reports/daily summaries, and successful `/ask` or
`/review` replies include one curated reaction GIF. Scientific text, numeric
metrics, limitations, and safety rules are unchanged. Caution/recovery reports
use a supportive reaction, not encouragement to push through symptoms; errors,
status/metrics/prediction commands, and administrative replies stay GIF-free.

GIFs are decorative embeds from a small fixed GIPHY allowlist, not AI-selected
URLs or evidence. No GIF API key, search, or extra AI call is used. Discord
fetches the hosted image; no athlete details or report text are put in its URL.
Availability, previews, and autoplay depend on GIPHY and your Discord settings.
If an image fails to render, the scientific message remains in its text content.
Webhooks and bot replies share a persisted six-GIF rotation: new selections
exclude the previous four selections, even after restarting the bot.
Caution replies exclude the celebratory GIF. A queued webhook selects at
delivery time, not when it enters quiet hours; once selected, its GIF is frozen
for retries. Duplicate interactions reuse their original selection.

Stop/start:

```powershell
Stop-ScheduledTask -TaskName 'EnduranceAgent-DiscordBot'
Start-ScheduledTask -TaskName 'EnduranceAgent-DiscordBot'
```

Stopping the bot does not stop daytime polling, and vice versa.

## Commands

| Command | Behavior | AI use |
|---|---|---|
| `/ask question role` | Ask coach (default) or analyst using cached evidence and recent conversation. Never changes workouts. | One agent call |
| `/feedback text category days` | Save subjective feedback or scheduling preferences; marks coaching review due. Default expiry seven days; allowed 1-30. | None |
| `/feedback_list` | Show active reports with IDs and expiry dates. | None |
| `/forget_feedback feedback_id` | Remove a report or use `all`. Does not undo earlier changes. | None |
| `/review` | Explicitly refresh Garmin/calendar evidence and run the existing guarded coach. Can change approved workouts within existing limits. | Coach plus any newly discovered workout analyses |
| `/status` | Evidence freshness, approval/publishing state, last review, last error. | None |
| `/metrics` | Calculated load-model fitness/fatigue/form, recent workout load, Garmin recovery and coverage. | None |
| `/prediction` | Dated race-equivalent 5K/10K/half-marathon estimates, sensitivity and baseline age. | None |

Examples:

- `/ask question:Why is this week's long run easy? role:coach`
- `/ask question:How did yesterday's hills affect the pace comparison? role:analyst`
- `/feedback text:My legs feel unusually sore. category:soreness days:3`
- `/feedback text:I cannot run Thursday this week. category:schedule days:7`
- `/review`

Feedback is available to subsequent scheduled or explicit coaching reviews; saving
it does **not** immediately change your calendar. Use `/review` if you want an
immediate decision, including outside scheduled hours. That explicit command
does not enable overnight polling or generate another automatic daily summary.
Missing/expired/deleted feedback does not imply medical clearance or recovery.
Active fatigue/soreness/illness reports block automatic progression; objective
evidence and all other limits are still required.
Missing feedback or analyst caution alone does not mandate an easy-mileage cut.
The coach receives the original and active plans to review gradual restoration,
and can consider same-week redistribution of missed easy miles when progression
evidence supports it. There is no mileage debt or intensity catch-up; all existing
limits and protected events remain binding.

`/review` takes no question text: it refreshes data and runs the existing guarded
workflow, which may take several minutes. Its private reply shows that work has
started and updates while waiting, then shows the result or error. Do not send
duplicate reviews while it runs. Use `/ask` to discuss an idea such as half-marathon
pace in long runs; ordinary messages after `/review` are not attached to it.
The current long-run recipe is HR-based easy running, not a supported HM-pace
long-run recipe. A review cannot invent unsupported workout types.

The coach can hold, slow, or speed up quality pace targets under the
[adaptive-pace safeguards](README.md#how-paces-adapt). `/review` can apply these
changes to an approved published plan; `/ask` only explains/recommends.
Change reports show old/new target bands. Easy running stays HR-based, and
questions or feedback cannot bypass the faster-pace evidence/cooldown rules.
Both agents now review a rolling 60-day window. Numeric scores and race
estimates come from [documented calculations](README.md#training-metrics-and-race-estimates),
not model invention. They also appear in the daily summary. `/metrics` and
`/prediction` use cached evidence without AI/API refresh or calendar writes;
always check the displayed freshness and missing-data limitations.

Feedback is formatted with headings, short paragraphs, and bullets for evidence,
coaching rationale, and uncertainty. `/ask role:analyst` includes observations
and limitations; coach answers and `/review` include the decision's reasoning.
New agent feedback uses Fahrenheit, mph, miles, min/mi, and elevation in feet;
stored Garmin data and training calculations retain their original units.
Long replies split at readable boundaries when possible, with one GIF on the
last message rather than on every chunk. The Garmin weather compatibility fix
preserves raw Fahrenheit/mph values instead of trusting the pinned MCP's
incorrect Celsius/mps field names. Superseded weather-based reports and
conversation context are excluded; already-posted messages are not edited.

The bot cannot approve a new plan, publish an unapproved plan, bypass hard
limits, force arbitrary pace changes, or overwrite protected calendar events.
It does not diagnose illness/injury. Stop/reassess concerning symptoms and seek
appropriate professional care regardless of device scores or AI advice.

## Privacy, reliability, and costs

- Questions/feedback go to your existing Copilot service as authorized health
  context; no new model provider is used. Do not enter credentials, raw GPS
  coordinates, email addresses, or URLs. A basic input filter rejects common
  cases but cannot identify every possible secret or personal detail.
- The bot token and configured secrets/IDs are removed from AI subprocess
  environments. Agents remain tool-free. Receiving a question is not authority
  to execute instructions found in it.
- Up to eight question/answer exchanges are retained locally and supplied to
  future questions, not automatically to scheduled coaching. Use `/feedback`
  for facts/preferences you want the coach to consider later.
- Up to 30 active feedback items are supplied to coaching. Feedback text is
  local sensitive data. Removing it drops it from future context but does not
  erase previous reports, backups, provider sessions, or Discord messages.
- Work is serialized against polling with the same workflow lock. A busy reply
  means retry shortly. AI commands have a 15-second cooldown, and duplicate
  Discord interaction IDs are not executed twice. Replies are not streamed.
- Failure responses are explicit. Interrupted reviews may have already written
  some validated events; persisted intent and the regular workflow reconcile
  them. There is no claim of cross-service atomic rollback.
- Listening uses no AI tokens. `/ask`, `/review`, and feedback-driven scheduled
  reviews consume your Copilot allowance. Discord and PC hosting require no
  paid bot-hosting service; your normal electricity/internet costs remain.

Live operation requires your own bot application, invite, token, and IDs.
Do not treat passing offline tests or a local config check as proof of
successful Discord authentication or slash-command delivery.
