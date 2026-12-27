# garmin-owl

Ask Claude, or another MCP app, about your Garmin data: sleep, recovery, workouts, and long-term trends. You can also log symptoms and workout notes just by saying so.

- **Private:** it runs on your computer, with no server or account in between.
- **Careful:** nothing is saved to Garmin until you confirm it.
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
- "How have my resting HR and HRV changed over the last year?"
- "Log a headache today."

## What you can ask about

- **Your day:** sleep, HRV, resting HR, stress, Body Battery, training readiness, cycle phase
- **Your workouts:** details, comparisons, weekly totals, or one climb in depth
- **Your training:** load, zones, running tolerance, VO2 max
- **Your history:** trends over up to three years
- **Your symptoms:** what you logged, next to your sleep, HRV, or cycle

See the [full list and limits](docs/reference.md#tools).

## Log symptoms and workout notes

Just say it in your own words. The assistant shows you what it will save, and saves it to Garmin only after you say yes.

**Symptoms**

- "Log a headache today."
- "I slept too hot last night, note that down."
- "Add 'sore throat' to my symptoms."

They appear in the Garmin Connect app under **Lifestyle Logging**. You can use Garmin's own items, such as illness or migraines, or add your own. Each is a simple yes or no, or a number if you want to rate how bad it was.

You can only log a symptom from the day you added it. For anything earlier, use [your own events](#add-things-garmin-doesnt-know).

**Workout notes**

- "Add to today's workout: bench 5×5 at 27.5 kg."

The note goes into that activity's description in Garmin Connect. Nothing else about the activity changes.

**Prefer read-only?** In Claude Desktop, open the extension's settings, switch off **Allow writing notes and symptoms**, and restart. For other apps, and for exactly what can be changed, see [Writing to Garmin](docs/reference.md#writing-to-garmin).

## Add things Garmin doesn't know

A new medication, the flu, or a trip can explain a trend. Write them in a file at `~/.garmin-owl/events.toml`:

```toml
[[event]]
date = 2026-03-01
end_date = 2026-06-30    # optional
label = "Started new medication"

[[event]]
date = 2026-01-12
label = "Flu"
```

They then show up when you ask about that period. The file stays on your computer.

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
