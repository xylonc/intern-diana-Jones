"""Health report for the admin chat: is the pipeline running, and what is it seeing?

Reads only what past runs recorded in `runs` -- it never re-fetches the boards.
A live probe would cheerfully report "sources OK" while the pipeline cron had
been dead for a week; recorded history is what makes that detectable.

Never calls get_updates(): the README's single-owner contract on `tg_offset`
means only `main.py register` may poll Telegram.
"""
import json

from bot.config import (
    HEALTH_RETENTION_DAYS,
    HEALTH_STALE_HOURS,
    HEALTH_TZ_OFFSET_HOURS,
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


def collect(connection) -> dict:
    """Snapshot the last completed run plus 24h aggregates."""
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

    # Best each source fetched in 24h -- the baseline a current 0 is judged against.
    best_24h: dict[str, int] = {}
    for row in connection.execute(
        "SELECT per_source FROM runs "
        "WHERE finished_at IS NOT NULL AND started_at >= datetime('now', '-24 hours')"
    ):
        for name, counts in _per_source(row["per_source"]).items():
            best_24h[name] = max(best_24h.get(name, 0), counts["fetched"])

    subscribers = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]

    return {
        "last": last,
        "per_source": _per_source(last["per_source"]) if last else {},
        "errors": json.loads(last["error_detail"]) if last and last["error_detail"] else [],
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
    return {
        name: v if isinstance(v, dict) else {"fetched": v, "kept": v}
        for name, v in parsed.items()
    }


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

    # A source at 0 that produced jobs earlier today is the silent-death case a
    # plain job count would hide.
    # Guarded on a non-empty breakdown: a run with no per_source recorded tells
    # us nothing about the sources, and must not read as "all of them died".
    dark = [
        name for name, best in snap["best_24h"].items()
        if best > 0 and snap["per_source"].get(name, {}).get("fetched", 0) == 0
    ] if snap["per_source"] else []
    if dark:
        found.append((
            "source_dark",
            "⚠️ Returned nothing this run but had results in 24h: " + ", ".join(sorted(dark)),
        ))

    return found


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
            f"Last run: fetched {last['fetched']} → kept {last['kept']} → "
            f"new {last['inserted']} → notified {last['notified']}"
        )
        if snap["per_source"]:
            lines.append(
                "Per source (fetched→kept): "
                + " · ".join(
                    f"{n} {c['fetched']}→{c['kept']}"
                    for n, c in sorted(snap["per_source"].items())
                )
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
