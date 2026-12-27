# Changelog

## Unreleased

- Add symptoms from Garmin's Lifestyle Logging: `get_symptom_log` and `get_symptom_items` read them, `preview_symptom_entry`/`commit_symptom_entry` log one, and `preview_symptom_item`/`commit_symptom_item` add one to your list. Every write needs a confirmed preview and is recorded first in `~/.garmin-owl/symptom-log.jsonl`.
- The setting that allows writing notes now covers symptoms too, and is named **Allow writing notes and symptoms**. If you turned it off, it stays off.
- Require `garminconnect` 0.3.23, which added the lifestyle endpoints.
- A year of daily metrics now takes about 16 Garmin requests instead of about 42, because resting HR, Body Battery and stress come from one range read. The first request after updating reads these metrics again once.
- Training readiness has a range read too: a year takes one request instead of hundreds spread over several calls, `get_recovery_trend` no longer reads it day by day, and `get_data_coverage` reports Garmin's own first and last date instead of the locally cached ones.
- `garmin-owl` no longer saves your Garmin display name next to the tokens, and deletes the file earlier versions wrote. `garmin-owl-auth` now asks Garmin whether saved tokens still work instead of only checking that they load.

## 0.5.3

- Update `mcp` to 2.3.0 and refresh `certifi`, `urllib3`, `pyjwt` and `opentelemetry-api` to versions that fix known vulnerabilities. The `mcp` ones affect HTTP servers and clients; `garmin-owl` is a stdio-only server.
- Every tool now declares all four MCP behavior hints: `idempotentHint` was missing on the read-only tools.
- Remove the ChatGPT Desktop plugin. `garmin-owl` now targets Claude and [other MCP apps](docs/reference.md#other-mcp-apps).

## 0.5.2

- Activities now include Garmin's estimated sweat loss (`estimated_sweat_loss_ml`), the Body Battery change over the activity, resting calories, Garmin's primary benefit (for example `TEMPO`) and the anaerobic training-effect label.
- Cache schema 11 stores these fields. Activities cached earlier are re-read from Garmin once.

## 0.5.1

- Connect to Garmin over IPv4 first, with IPv6 as fallback. On networks with broken IPv6, starting up and parallel reads could stall for over a minute and time out.

## 0.5.0

- Add `preview_activity_note` and `commit_activity_note`: add to or replace the description of one existing activity after a confirmed preview. No other field can be changed.
- Writing is **on by default**. Turn it off with the extension's **Allow writing activity notes** setting or `GARMIN_OWL_ENABLE_WRITES=0`; the note tools are then not registered.
- Every write is recorded first in `~/.garmin-owl/activity-notes-log.jsonl`.
