"""OpenAI Codex (ChatGPT plan) limits without an API key: reads the newest
`token_count` event with `rate_limits` in Codex's own session logs
($CODEX_HOME/sessions/**/rollout-*.jsonl, default ~/.codex/sessions).
primary = the ~5 h window, secondary = the weekly window, each with used_percent
and resets_at (or resets_in_seconds). Current Codex builds sometimes log
rate_limits: null (notably `codex exec`); then the latest known values are used,
and a window whose reset time has passed is reported as 0 %."""

import datetime as dt
import json
import math
import os
from pathlib import Path

from .. import ProviderError, entry, iso, utcnow


def _window_name(minutes) -> str:
    try:
        m = float(minutes)
    except (TypeError, ValueError):
        return "Codex"
    if m >= 9000:
        return "Codex week"
    return f"Codex {round(m / 60)}h"


def _limit_lines(stream):
    """Read newest first, keeping only one block and any unfinished row."""
    pos = stream.seek(0, os.SEEK_END)
    parts = []
    while pos:
        size = min(pos, 64 * 1024)
        pos -= size
        stream.seek(pos)
        block = stream.read(size)
        if len(block) != size:
            return  # Truncated during the scan. Don't splice unrelated fragments.
        rows = block.split(b"\n")
        # Only the first row can extend into the preceding block. Join it once,
        # before decoding, even if a UTF-8 character straddles the boundary.
        for row in reversed(rows[1:] if pos else rows):
            if parts:
                parts.append(row)
                row = b"".join(reversed(parts))
                parts.clear()
            if b"rate_limits" in row:
                yield from reversed(row.decode(errors="replace").splitlines())
        if pos:
            parts.append(rows[0])


def _limits_from_file(path: Path):
    with path.open("rb") as stream:
        for line in _limit_lines(stream):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            payload = event.get("payload") if isinstance(event, dict) else None
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits")
            if isinstance(limits, dict) and limits:
                yield limits, event.get("timestamp"), path


def _recent_limits(root: Path, max_files: int = 30):
    files = []
    for f in root.glob("**/rollout-*.jsonl"):
        try:
            files.append((f.stat().st_mtime, f))
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    for _, f in files[:max_files]:
        try:
            yield from _limits_from_file(f)
        except OSError:
            continue


def latest_limits(root: Path, max_files: int = 30):
    """Return the newest raw limits, timestamp and source path."""
    return next(_recent_limits(root, max_files), (None, None, None))


def fetch(cfg, ctx):
    root = Path(os.path.expanduser(cfg.get("sessionsDir") or
                                   os.path.join(os.environ.get("CODEX_HOME", "~/.codex"), "sessions")))
    if not root.is_dir():
        raise ProviderError("codex: no session logs (run codex once)")
    # Some token counts contain only plan metadata or empty windows. Keep
    # scanning until we can display at least one percentage from a single event.
    for limits, ts, f in _recent_limits(root):
        rows = _entries(limits, ts, f)
        if rows:
            return rows
    raise ProviderError("codex: no rate-limit data in the logs yet")


def _entries(limits, ts, f):
    try:
        at = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        try:
            at = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc)
        except OSError:
            return []
    now = utcnow()
    out = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not isinstance(w, dict):
            continue
        try:
            used = float(w.get("used_percent"))
            if not math.isfinite(used):
                continue
            reset = None
            if w.get("resets_at"):
                reset = dt.datetime.fromtimestamp(float(w["resets_at"]), dt.timezone.utc)
            elif w.get("resets_in_seconds") is not None:
                reset = at + dt.timedelta(seconds=float(w["resets_in_seconds"]))
            if reset and reset <= now:
                used, reset = 0.0, None
            out.append(entry(_window_name(w.get("window_minutes")), used, 100, "%", iso(reset),
                             source="codex logs", observedAt=iso(at)))
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return out
