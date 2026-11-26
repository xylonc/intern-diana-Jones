"""Health report for the admin chat: is the pipeline running, and what is it seeing?

Reads only what past runs recorded in `runs` -- it never re-fetches the boards.
A live probe would cheerfully report "sources OK" while the pipeline cron had
been dead for a week; recorded history is what makes that detectable.

Never calls get_updates(): the README's single-owner contract on `tg_offset`
means only `main.py register` may poll Telegram.
"""
import json
import re

from bot.config import (
    HEALTH_RETENTION_DAYS,
    HEALTH_SOURCE_STALE_HOURS,
    HEALTH_STALE_HOURS,
    HEALTH_TZ_OFFSET_HOURS,
    HEALTH_WORKDAY_STALE_HOURS,
    TELEGRAM_CHAT_ID,
)
from bot.db import get_connection, init_db
from bot.telegram import send_message

# A run in flight has finished_at NULL through no fault of its own. Only treat
# one as dead once it's older than a pipeline pass could plausibly take.
IN_FLIGHT_GRACE_MINUTES = 15


def _local(expr: str) -> str:
    """SQL expression rendering a stored UTC timestamp in the configured local time.

    SQLite's strftime has no %b (month name) -- using one yields NULL, not an error.
    """
    sign = "+" if HEALTH_TZ_OFFSET_HOURS >= 0 else "-"
    return f"strftime('%d/%m %H:%M', {expr}, '{sign}{abs(HEALTH_TZ_OFFSET_HOURS)} hours')"


def _age(hours: float) -> str:
    minutes = int(hours * 60)
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 60 * 48:
        return f"{minutes // 60}h {minutes % 60}m"
    return f"{minutes // (60 * 24)} days"


def _source_of(name: str) -> str:
    """"workday:ocbc" / "workday/dbs: HTTPError 429" / "careersgov: ..." -> source."""
    m = re.match(r"[a-z]+", name)
    return m.group(0) if m else name


def _errors(blob) -> list[str]:
    try:
        parsed = json.loads(blob) if blob else []
    except ValueError:
        return []
    return [str(e) for e in parsed] if isinstance(parsed, list) else []


def _latest_by_source(connection) -> dict[str, dict]:
    """Each source's view from the latest completed run that COVERED it.

    The overall last run is no longer a picture of every source: Workday is
    polled only by its own hourly cron, so the run before the daily digest is
    almost never a Workday run. Reading just that run hid Workday's errors,
    empty sweeps and truncation entirely.
    """
    latest: dict[str, dict] = {}
    rows = connection.execute(
        """
        SELECT id, per_source, error_detail,
               (julianday('now') - julianday(finished_at)) * 24.0 AS hours_ago
        FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC
        """
    )
    for row in rows:
        per_source = _per_source(row["per_source"])
        errors = _errors(row["error_detail"])
        for source in {_source_of(k) for k in per_source} - set(latest):
            latest[source] = {
                "run_id": row["id"],
                "hours_ago": row["hours_ago"],
                "per_source": {k: v for k, v in per_source.items()
                               if _source_of(k) == source},
                "errors": [e for e in errors if _source_of(e) == source],
            }
    return latest


def _stale_sources(latest: dict[str, dict]) -> list[tuple[str, float | None, float]]:
    """Enabled sources whose latest completed pass is older than their threshold.

    "Completed pass" means the source was covered by a finished run, whatever its
    boards returned: staleness answers "is its cron alive?", source_errors
    answers "is it working?". Merging them would report one cause twice.
    """
    from bot.pipeline import OWN_CADENCE, _source_factories   # avoid import cycle

    stale = []
    for source in sorted(_source_factories()):
        threshold = (HEALTH_WORKDAY_STALE_HOURS if source in OWN_CADENCE
                     else HEALTH_SOURCE_STALE_HOURS)
        hours = latest.get(source, {}).get("hours_ago")
        if hours is None or hours >= threshold:
            stale.append((source, hours, threshold))
    return stale


def collect(connection) -> dict:
    """Snapshot the last completed run, each source's latest view, and 24h aggregates."""
    last = connection.execute(
        f"""
        SELECT *,
               (julianday('now') - julianday(finished_at)) * 24.0 AS hours_ago,
               {_local('finished_at')} AS finished_local
        FROM runs
        WHERE finished_at IS NOT NULL
        ORDER BY id DESC LIMIT 1
        """
    ).fetchone()

    started_24h = connection.execute(
        "SELECT COUNT(*) AS n FROM runs WHERE started_at >= datetime('now', '-24 hours')"
    ).fetchone()["n"]

    unfinished = connection.execute(
        "SELECT COUNT(*) AS n FROM runs "
        "WHERE finished_at IS NULL "
        "  AND started_at >= datetime('now', '-24 hours') "
        "  AND started_at <  datetime('now', ?)",
        (f"-{IN_FLIGHT_GRACE_MINUTES} minutes",),
    ).fetchone()["n"]

    totals = connection.execute(
        """
        SELECT COALESCE(SUM(fetched), 0)  AS fetched,
               COALESCE(SUM(inserted), 0) AS inserted,
               COALESCE(SUM(notified), 0) AS notified
        FROM runs
        WHERE finished_at IS NOT NULL AND started_at >= datetime('now', '-24 hours')
        """
    ).fetchone()

    # Most each source SAW in 24h -- the baseline a current 0 is judged against.
    # Keyed on `raw`, matching the source_dark check: a source that returns
    # nothing because its cache is warm is alive, and must not set a baseline it
    # will then fail against.
    best_24h: dict[str, int] = {}
    for row in connection.execute(
        "SELECT per_source FROM runs "
        "WHERE finished_at IS NOT NULL AND started_at >= datetime('now', '-24 hours')"
    ):
        for name, counts in _per_source(row["per_source"]).items():
            best_24h[name] = max(best_24h.get(name, 0), counts["raw"])

    subscribers = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]

    latest = _latest_by_source(connection)
    per_source: dict[str, dict] = {}
    older: dict[str, float] = {}         # key -> hours ago, for keys not from `last`
    errors: list[str] = []
    for source in sorted(latest):
        view = latest[source]
        per_source.update(view["per_source"])
        errors += view["errors"]
        if last is not None and view["run_id"] != last["id"]:
            older.update({k: view["hours_ago"] for k in view["per_source"]})
    if last is not None:
        # Errors no covered source claims would otherwise vanish; keep them.
        errors += [e for e in _errors(last["error_detail"])
                   if _source_of(e) not in latest]

    return {
        "last": last,
        "last_per_source": _per_source(last["per_source"]) if last else {},
        "per_source": per_source,
        "per_source_older": older,
        "stale_sources": _stale_sources(latest),
        "errors": errors,
        "started_24h": started_24h,
        "unfinished": unfinished,
        "totals": totals,
        "best_24h": best_24h,
        "subscribers": subscribers,
    }


def _per_source(blob) -> dict[str, dict[str, int]]:
    """Parse the per_source JSON, tolerating rows written before it held dicts."""
    try:
        parsed = json.loads(blob) if blob else {}
    except ValueError:
        return {}

    out: dict[str, dict[str, int]] = {}
    for name, value in parsed.items():
        counts = dict(value) if isinstance(value, dict) else {"fetched": value, "kept": value}
        # Rows written before `raw` existed: those sources returned everything
        # they saw, so fetched IS the raw count. Defaulting to 0 instead would
        # make every historical row read as a dead source.
        counts.setdefault("raw", counts.get("fetched", 0))
        out[name] = counts
    return out


def anomalies(snap: dict) -> list[tuple[str, str]]:
    """Problems worth waking the admin for, as (stable_code, human_text) pairs."""
    found = []
    last = snap["last"]

    if last is None:
        found.append(("no_runs", "🔴 No completed pipeline run has ever been recorded."))
    elif last["hours_ago"] >= HEALTH_STALE_HOURS:
        found.append((
            "stale",
            f"🔴 No completed run for {_age(last['hours_ago'])} "
            f"(threshold {HEALTH_STALE_HOURS}h) — is the pipeline cron alive?",
        ))

    # Only when the whole pipeline isn't already flagged stale: one dead box
    # should read as one problem, not one line per source.
    if last is not None and last["hours_ago"] < HEALTH_STALE_HOURS:
        stale = snap.get("stale_sources", [])
        if stale:
            found.append((
                "source_stale",
                "⚠️ Not polled recently: " + ", ".join(
                    f"{name} never" if hours is None
                    else f"{name} {_age(hours)} ago (threshold {threshold:g}h)"
                    for name, hours, threshold in stale
                ) + " — cron line or lock skipping it?",
            ))

    if snap["unfinished"]:
        found.append((
            "unfinished",
            f"⚠️ {snap['unfinished']} run(s) started but never finished — crashing mid-pass.",
        ))

    if snap["errors"]:
        found.append((
            "source_errors",
            "⚠️ Source failures: " + ", ".join(snap["errors"]),
        ))

    # A source that SAW nothing, having seen postings earlier today, is the
    # silent-death case a plain job count would hide.
    #
    # Judged on `raw` (postings walked), never on `fetched` (postings returned).
    # Workday drops already-known postings before returning them, so a perfectly
    # healthy tenant returns 0 on nearly every run; checking `fetched` would fire
    # this alert hourly. A tenant walking 1037 postings is alive no matter how
    # many survived the cache; one walking 0 is not.
    #
    # ABSENT and ZERO are different facts, and conflating them is a false alarm.
    # Runs can be partial (`main.py workday` fetches one source on its own cron
    # cadence), so a name MISSING from per_source means "this run did not cover
    # that source", while a name PRESENT with fetched 0 means "it ran and came
    # back empty". Only the latter is an anomaly. Key presence in per_source
    # already records the coverage, so this needs no schema column.
    # The `if per_source` guard is subsumed: an empty breakdown tells us nothing
    # about any source, and now skips every name for exactly that reason.
    per_source = snap["per_source"]
    dark = [
        name for name, best in snap["best_24h"].items()
        if best > 0
        and name in per_source
        and per_source[name].get("raw", 0) == 0
    ]
    if dark:
        found.append((
            "source_dark",
            "⚠️ Saw nothing this run but had postings in 24h: " + ", ".join(sorted(dark)),
        ))

    # An incomplete sweep reports a clean number that happens to be wrong, which
    # is worse than an obvious failure -- the counts below it are lower bounds.
    truncated = sorted(name for name, counts in per_source.items()
                       if counts.get("truncated"))
    if truncated:
        found.append((
            "source_truncated",
            "⚠️ Incomplete sweep (hit the page cap, counts are lower bounds): "
            + ", ".join(f"{name} stopped at {per_source[name].get('raw', 0)}"
                        for name in truncated),
        ))

    return found


def _scope(snap: dict) -> str:
    """" (workday only)" when the last run was partial, else "".

    Runs can cover a subset of sources (`main.py workday`), which would otherwise
    make the funnel line read as a whole-pipeline pass. Derived from per_source
    keys -- the same coverage record source_dark uses. Sub-keys collapse to their
    source, so four Workday tenants read as "workday", not four names.
    """
    covered = {name.split(":", 1)[0]
               for name in snap.get("last_per_source", snap["per_source"])}
    known = {name.split(":", 1)[0] for name in snap["best_24h"]}
    if covered and known and covered < known:
        return f" ({', '.join(sorted(covered))} only)"
    return ""


def format_report(snap: dict, found: list[tuple[str, str]]) -> str:
    last = snap["last"]
    lines = ["🩺 intern-bot health"]

    if found:
        lines += [""] + [text for _, text in found]

    lines.append("")
    if last is None:
        lines.append("No completed runs recorded yet.")
    else:
        status = "✅" if not found else "⚠️"
        lines.append(f"Last run: {last['finished_local']} ({_age(last['hours_ago'])} ago) {status}")
        lines.append(f"Runs in 24h: {snap['started_24h']} · unfinished: {snap['unfinished']}")
        lines.append("")
        lines.append(
            f"Last run{_scope(snap)}: fetched {last['fetched']} → kept {last['kept']} → "
            f"new {last['inserted']} → notified {last['notified']}"
        )
        if snap["per_source"]:
            # One line per key: Workday reports per tenant, so this list grows
            # with the tenant count and no longer fits a single readable line.
            # Each source's latest pass, not only the last run's: keys from an
            # earlier run say how old they are.
            lines.append("Per source (saw→fetched→kept):")
            older = snap.get("per_source_older", {})
            for name, counts in sorted(snap["per_source"].items()):
                mark = " ⚠️ truncated" if counts.get("truncated") else ""
                age = f" ({_age(older[name])} ago)" if name in older else ""
                lines.append(
                    f"  {name} {counts['raw']}→{counts['fetched']}→{counts['kept']}{mark}{age}"
                )
        totals = snap["totals"]
        lines.append("")
        lines.append(
            f"24h totals: fetched {totals['fetched']} · "
            f"new {totals['inserted']} · notified {totals['notified']}"
        )

    lines.append(f"Subscribers: {snap['subscribers']}")
    return "\n".join(lines)


def send_health() -> None:
    """Send the daily report to the admin chat, healthy or not."""
    init_db()
    connection = get_connection()
    try:
        connection.execute(
            "DELETE FROM runs WHERE started_at < datetime('now', ?)",
            (f"-{HEALTH_RETENTION_DAYS} days",),
        )
        connection.commit()

        snap = collect(connection)
        report = format_report(snap, anomalies(snap))
        if not TELEGRAM_CHAT_ID:
            print(report)
            return
        send_message(report, TELEGRAM_CHAT_ID)
    finally:
        connection.close()
