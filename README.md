# garmin-owl

Ask Claude, or another MCP app, about your Garmin data: sleep, HRV, recovery, workouts, training load, and long-term trends.

- **Private:** runs on your computer. There is no server or account in between.
- **Careful:** it only reads, with two exceptions: it can write an activity's notes and log symptoms, each after you confirm a preview. [You can turn that off](#writing-activity-notes-and-symptoms-optional).
- **Honest:** when Garmin has no value, it says so instead of guessing.

Works on macOS and Ubuntu Linux.

## What you need

- [Claude Desktop](https://claude.ai/download) (or [another MCP app](docs/reference.md#other-mcp-apps))
- A Garmin Connect account
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) and Git

## Setup

### 1. Sign in to Garmin

Run this once in a terminal:

```bash
git clone https://github.com/xichen-de/garmin-owl.git
cd garmin-owl
uv sync --locked
uv run garmin-owl-auth
```

Enter your Garmin email, password and MFA code. Your password isn't saved, only a session token in `~/.garminconnect`. Keep that folder private.

### 2. Install the extension

1. Download the latest `.mcpb` file from [Releases](https://github.com/xichen-de/garmin-owl/releases).
2. Drag it into Claude Desktop → **Settings** → **Extensions**, then enable it.
3. Start a new chat.

Using another MCP app? Follow [Other MCP apps](docs/reference.md#other-mcp-apps) instead.

### 3. Ask

- "Summarize my recovery today."
- "How did I sleep last night?"
- "Compare my last two runs."
- "How have my resting HR and HRV changed month by month over the last year?"
- "Show my VO2 max since I got my watch."

## What it can answer

- **Any day:** sleep, HRV, resting HR, stress, Body Battery, training readiness, cycle phase
- **Workouts:** activity lists, details with your own notes and effort ratings, comparisons, weekly totals
- **One workout in depth (only when you ask about that workout):** per-sample HR, pace, cadence, elevation, and respiration charts, climb-by-climb HR response, and the same hill compared across days, all without GPS
- **Training:** load and status, zones, running tolerance, VO2 max
- **Long-term:** daily history or monthly summaries over up to three years, and when your data starts

See the [full tool list and limits](docs/reference.md#tools).

## Add your own context (optional)

Trends often depend on things Garmin doesn't know about. Write them in `~/.garmin-owl/events.toml`:

```toml
[[event]]
date = 2026-03-01
end_date = 2026-06-30    # optional
label = "Started new medication"

[[event]]
date = 2026-01-12
label = "Flu"
```

Long-range answers include the events from the period they cover. garmin-owl only reads this file.

## Writing activity notes and symptoms (optional)

**Activity notes.** Tell the assistant what you trained and ask it to add that to the activity, for example "Add to today's workout: bench 5×5 at 27.5 kg". Then:

1. **Preview:** it shows the activity, its current description, and the resulting one (`preview_activity_note`, writes nothing).
2. **Confirm:** you say yes.
3. **Commit:** garmin-owl writes the note and reads it back to check it (`commit_activity_note`).

It can add to or replace the description of one existing activity of yours, up to 2,000 characters in total. It can't change any other field or any health data, and can't create or delete activities. If the description changed after the preview, the write is refused.

Every write first saves the old and new description in `~/.garmin-owl/activity-notes-log.jsonl`, so you can restore an earlier note by hand.

**Symptoms.** Say "Log a headache today, 3" and the same three steps apply (`preview_symptom_entry`, `commit_symptom_entry`). Entries go into Garmin's **Lifestyle Logging**, so you also see them in Garmin Connect. It can log Garmin's own life-status items (such as illness, migraines, injury) and your custom ones, and nothing else there.

A symptom Garmin doesn't have, such as a sore throat, is added to your list first (`preview_symptom_item`, `commit_symptom_item`), as yes/no or with a number from 1 to 25 that you can use for severity. Garmin tracks it from that day on, so earlier days can't be filled in. There is no field for free text. Changes are recorded in `~/.garmin-owl/symptom-log.jsonl`.

**Turning it off:** writing is on by default. In Claude Desktop, switch off **Allow writing notes and symptoms** in the extension's settings. In other apps, set `GARMIN_OWL_ENABLE_WRITES=0` in the server's `env`. Restart afterwards; the writing tools are then not available at all.

## Updating

Download the new `.mcpb` from [Releases](https://github.com/xichen-de/garmin-owl/releases) and drag it in again. Then run `git pull` in your `garmin-owl` folder. Your sign-in and cached data carry over.

## If something goes wrong

Check sign-in and the main reads (this shows pass/fail only, never your data):

```bash
uv run garmin-owl-smoke
```

- **"authentication expired" or "No local Garmin tokens":** run `uv run garmin-owl-auth` again.
- **"rate limit reached":** wait a few minutes and ask again.
- **Extension not showing:** restart Claude Desktop.

Anything else: see [Troubleshooting](docs/reference.md#troubleshooting).

## Privacy

- Your data goes only from Garmin to your computer and into your chat. There is no telemetry and no remote database.
- garmin-owl keeps a local cache so each day is fetched only once ([details](docs/reference.md#local-cache)).
- Whatever reaches your chat is handled under the privacy settings of Claude or your MCP app.
- This is not medical advice.

garmin-owl uses the unofficial [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect) client, so a change on Garmin's side can occasionally break a read until garmin-owl is updated.

## Uninstall

Remove the extension in Claude Desktop, then delete your `garmin-owl` folder. To also remove your data, delete the cache (`~/Library/Application Support/garmin-owl` on macOS, `~/.local/share/garmin-owl` on Linux) and `~/.garmin-owl`. Delete `~/.garminconnect` only if no other Garmin tool uses it.

---

Developing garmin-owl? See [CONTRIBUTING.md](CONTRIBUTING.md).
