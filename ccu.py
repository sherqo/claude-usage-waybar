#!/usr/bin/env python3
"""ccu - Claude subscription usage for Waybar.

Reads your Claude plan limits (5-hour session, weekly, and any model-specific
weekly limits) and prints a Waybar custom-module JSON line.

Credentials are read from the local Claude Code login
(~/.claude/.credentials.json). The token is only read, never refreshed or
rewritten, so this can't interfere with Claude Code. Claude Code refreshes the
token itself whenever you use it.
No dependencies outside the Python standard library.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VERSION = "0.1.0"

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_PAGE = "https://claude.ai/settings/usage"
OAUTH_BETA = "oauth-2025-04-20"
USER_AGENT = "claude-usage-waybar/" + VERSION

DEFAULT_FORMAT = "CC {fiveHour_pct}%"
DEFAULT_CACHE_TTL = 60
DEFAULT_TIMEOUT = 10

# (api key, short, label). Only meters present in the response are shown.
METERS = (
    ("five_hour", "5h", "5 hours"),
    ("seven_day", "7d", "Weekly"),
    ("seven_day_opus", "7d", "Opus"),
    ("seven_day_sonnet", "7d", "Sonnet"),
    ("seven_day_oauth_apps", "7d", "Apps"),
)

# Format-template names, kept close to ocgo's ({fiveHour_pct}, {week_pct}, ...).
FORMAT_NAMES = {
    "five_hour": "fiveHour",
    "seven_day": "week",
    "seven_day_opus": "opus",
    "seven_day_sonnet": "sonnet",
    "seven_day_oauth_apps": "apps",
}

PLAN_NAMES = {
    "pro": "Pro",
    "max": "Max",
    "team": "Team",
    "enterprise": "Enterprise",
}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def _xdg(env: str, fallback: str) -> Path:
    value = os.environ.get(env)
    return Path(value).expanduser() if value else Path.home() / fallback


CACHE_HOME = _xdg("XDG_CACHE_HOME", ".cache")
CONFIG_HOME = _xdg("XDG_CONFIG_HOME", ".config")

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
CLAUDE_CREDENTIALS = CLAUDE_DIR / ".credentials.json"

CONFIG_PATH = CONFIG_HOME / "claude-usage" / "config.json"
CACHE_DIR = CACHE_HOME / "claude-usage"
STATUS_CACHE = CACHE_DIR / "status.json"


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


@dataclass
class Token:
    access: str
    expires_ms: int | None = None
    plan: str | None = None
    tier: str | None = None
    source: str = "unknown"

    def expired(self, skew_seconds: int = 30) -> bool:
        if not self.expires_ms:
            return False
        return self.expires_ms <= int(time.time() * 1000) + skew_seconds * 1000


class ApiError(Exception):
    def __init__(self, status: int | None, message: str):
        self.status = status
        self.message = message
        super().__init__(message)


def _read_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _write_json_atomic(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)


def load_config(path: Path | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {
        "format": DEFAULT_FORMAT,
        "cache_ttl": DEFAULT_CACHE_TTL,
        "timeout": DEFAULT_TIMEOUT,
        "access_token": "",
    }
    data = _read_json(path or CONFIG_PATH)
    if isinstance(data, dict):
        config.update({k: v for k, v in data.items() if v is not None})
    return config


def _token_from_claude_code(path: Path | None = None) -> Token | None:
    data = _read_json(path or CLAUDE_CREDENTIALS)
    entry = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(entry, dict) or not entry.get("accessToken"):
        return None
    expires = entry.get("expiresAt")
    return Token(
        access=str(entry["accessToken"]),
        expires_ms=int(expires) if expires else None,
        plan=entry.get("subscriptionType") or None,
        tier=entry.get("rateLimitTier") or None,
        source="claude-code",
    )


def collect_credentials(config: dict[str, Any]) -> list[Token]:
    """Build the credential candidates, most preferred first."""
    tokens: list[Token] = []

    def add(token: Token | None) -> None:
        if token and token.access and not any(t.access == token.access for t in tokens):
            tokens.append(token)

    if os.environ.get("CLAUDE_USAGE_ACCESS_TOKEN"):
        add(Token(access=os.environ["CLAUDE_USAGE_ACCESS_TOKEN"], source="env"))
    if config.get("access_token"):
        add(Token(access=str(config["access_token"]), source="config"))
    add(_token_from_claude_code())
    return tokens


def current_plan() -> str | None:
    token = _token_from_claude_code()
    return token.plan if token else None


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def _get_json(url: str, token: str, timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": OAUTH_BETA,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError(exc.code, detail or f"HTTP {exc.code}") from exc
    except Exception as exc:
        raise ApiError(None, str(exc)) from exc


def fetch_status(config: dict[str, Any], *, debug: bool = False) -> dict[str, Any]:
    timeout = int(config.get("timeout") or DEFAULT_TIMEOUT)
    tokens = collect_credentials(config)
    errors: list[str] = []
    last_status: int | None = None

    def log(message: str) -> None:
        if debug:
            print(f"ccu: {message}", file=sys.stderr)

    if not tokens:
        raise ApiError(
            None,
            "No Claude credentials found. Run `claude` and log in with /login.",
        )

    for token in tokens:
        if token.expired():
            log(f"token from {token.source} is expired")
            errors.append("session expired")
            last_status = 401
            continue
        try:
            log(f"trying OAuth token ({token.source})")
            return _get_json(USAGE_URL, token.access, timeout)
        except ApiError as exc:
            last_status = exc.status
            errors.append(f"{token.source}: HTTP {exc.status or '?'} {exc.message}")
            log(f"token failed: {exc.status} {exc.message}")

    raise ApiError(last_status, "; ".join(errors) or "could not fetch Claude usage")


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _pct(value: Any) -> float:
    try:
        return max(0.0, min(999.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _countdown(value: str | None) -> str:
    when = _parse_time(value)
    if not when:
        return "?"
    seconds = int((when - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return "now"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return "<1m"


def _local_time(value: str | None) -> str:
    when = _parse_time(value)
    return when.astimezone().strftime("%a %H:%M") if when else "?"


def parse_meters(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ApiError(None, "response was not a JSON object")

    parsed: dict[str, dict[str, Any]] = {}
    for key, short, label in METERS:
        raw = data.get(key)
        if not isinstance(raw, dict) or raw.get("utilization") is None:
            continue
        precise = raw.get("utilization_precise")
        pct = _pct(precise if precise is not None else raw.get("utilization"))
        parsed[key] = {
            "key": key,
            "short": short,
            "label": label,
            "pct": pct,
            "resets_at": raw.get("resets_at"),
            "resets_in": _countdown(raw.get("resets_at")),
        }
    if "five_hour" not in parsed and "seven_day" not in parsed:
        raise ApiError(None, "response did not include usage limits")
    return parsed


def _plan_name(plan: str | None) -> str:
    if not plan:
        return "Claude"
    return "Claude " + PLAN_NAMES.get(plan, plan.replace("_", " ").title())


def _worst(meters: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return max(meters.values(), key=lambda m: m["pct"])


def _format_values(meters: dict[str, dict[str, Any]], plan: str | None) -> dict[str, Any]:
    worst = _worst(meters)
    values: dict[str, Any] = {
        "plan": _plan_name(plan),
        "worst_pct": f"{worst['pct']:.0f}",
        "worst_window": worst["short"],
    }
    for key, short, label in METERS:
        name = FORMAT_NAMES[key]
        meter = meters.get(key)
        values[f"{name}_pct"] = f"{meter['pct']:.0f}" if meter else "-"
        values[f"{name}_pct1"] = f"{meter['pct']:.1f}" if meter else "-"
        values[f"{name}_reset"] = meter["resets_in"] if meter else "-"
        values[f"{name}_short"] = short
        values[f"{name}_label"] = label
    return values


def render_text(
    meters: dict[str, dict[str, Any]], template: str, plan: str | None = None
) -> str:
    values = _format_values(meters, plan)
    try:
        return template.format_map(values)
    except Exception:
        return DEFAULT_FORMAT.format_map(values)


def _extra_usage_line(data: dict[str, Any]) -> str | None:
    extra = data.get("extra_usage")
    if not isinstance(extra, dict) or not extra.get("is_enabled"):
        return None
    used = extra.get("used_credits")
    limit = extra.get("monthly_limit")
    if used is not None and limit:
        try:
            places = int(extra.get("decimal_places") or 2)
            scale = 10 ** places
            return f"Extra usage  ${float(used) / scale:.2f} / ${float(limit) / scale:.2f}"
        except (TypeError, ValueError):
            pass
    return "Extra usage: on"


def render_tooltip(
    data: dict[str, Any],
    meters: dict[str, dict[str, Any]],
    *,
    plan: str | None = None,
    stale_note: str | None = None,
) -> str:
    lines = [_plan_name(plan)]

    for key, _short, label in METERS:
        m = meters.get(key)
        if not m:
            continue
        lines.append(
            f"{label:<8} {m['pct']:5.1f}%   resets in {m['resets_in']}"
            f" ({_local_time(m['resets_at'])})"
        )

    breakdown = data.get("seven_day_breakdown")
    rows = breakdown.get("rows") if isinstance(breakdown, dict) else None
    if isinstance(rows, list):
        used = [
            r for r in rows
            if isinstance(r, dict) and (r.get("percent_of_limit") or 0) > 0
        ]
        if used:
            lines.append(
                "This week: "
                + ", ".join(f"{r.get('display_name', r.get('key'))} {r['percent_of_limit']}%" for r in used)
            )

    extra = _extra_usage_line(data)
    if extra:
        lines.append(extra)

    if stale_note:
        lines.append(stale_note)
    lines.append(f"Updated {datetime.now().strftime('%H:%M:%S')}")
    return "\n".join(lines)


def _class_for(meters: dict[str, dict[str, Any]]) -> str:
    worst = _worst(meters)["pct"]
    if worst >= 100:
        return "critical"
    if worst >= 80:
        return "high"
    if worst >= 50:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def read_cache(ttl: int) -> dict[str, Any] | None:
    data = _read_json(STATUS_CACHE)
    if not isinstance(data, dict) or "data" not in data:
        return None
    fetched_at = float(data.get("fetched_at") or 0)
    if ttl >= 0 and time.time() - fetched_at > ttl:
        return None
    return data


def read_any_cache() -> dict[str, Any] | None:
    data = _read_json(STATUS_CACHE)
    return data if isinstance(data, dict) and "data" in data else None


def write_cache(data: dict[str, Any]) -> None:
    try:
        _write_json_atomic(STATUS_CACHE, {"fetched_at": time.time(), "data": data})
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def is_auth_error(message: str, status: int | None) -> bool:
    if status in (401, 403):
        return True
    if status is not None:
        # 429 / 5xx and friends are transient, not a login problem.
        return False
    return any(m in message.lower() for m in ("expired", "credential", "unauthorized"))


def waybar_error(message: str, *, status: int | None = None) -> dict[str, Any]:
    auth = is_auth_error(message, status)
    if auth:
        short = "Auth Err"
    elif status == 429:
        short = "Rate Ltd"
    else:
        short = "Net Err"
    tooltip = f"Claude usage\n\n{message}"
    if auth:
        tooltip += "\n\nRun `claude` (it refreshes the login), or /login if that fails"
    else:
        tooltip += "\n\nClick to open claude.ai usage"
    return {
        "text": f"CC {short}",
        "tooltip": tooltip,
        "class": "critical",
        "alt": "error",
    }


def emit(output: dict[str, Any], *, pretty: bool = False) -> None:
    print(json.dumps(output, indent=2 if pretty else None, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ccu",
        description="Claude subscription usage for Waybar (5-hour and weekly limits)",
    )
    parser.add_argument(
        "--text", action="store_true", help="Human-readable output instead of Waybar JSON"
    )
    parser.add_argument("--json", action="store_true", help="Print the raw usage JSON")
    parser.add_argument("--refresh", action="store_true", help="Ignore the cache and fetch now")
    parser.add_argument("--config", type=Path, help="Config file path")
    parser.add_argument("--format", help="Waybar text template")
    parser.add_argument("--timeout", type=int, help="HTTP timeout in seconds")
    parser.add_argument("--debug", action="store_true", help="Log credential attempts to stderr")
    parser.add_argument("--version", action="version", version=f"ccu {VERSION}")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.format:
        config["format"] = args.format
    if args.timeout:
        config["timeout"] = args.timeout

    ttl = int(config.get("cache_ttl") or DEFAULT_CACHE_TTL)
    if args.refresh:
        ttl = -1

    plan = current_plan()
    cached = None if args.refresh else read_cache(ttl)
    if cached:
        data = cached["data"]
        stale_note = None
    else:
        try:
            data = fetch_status(config, debug=args.debug)
            write_cache(data)
            stale_note = None
        except ApiError as exc:
            if args.json:
                print(json.dumps({"error": exc.message, "status": exc.status}))
                return 1
            fallback = read_any_cache()
            if fallback:
                data = fallback["data"]
                age = max(0, int(time.time() - float(fallback.get("fetched_at") or 0)))
                hint = " - run `claude` to refresh login" if is_auth_error(exc.message, exc.status) else ""
                stale_note = f"Warning: refresh failed ({exc.message[:120]}){hint}; data is {age // 60}m old"
            else:
                if args.text:
                    print(f"Claude usage: {exc.message}", file=sys.stderr)
                    return 1
                emit(waybar_error(exc.message, status=exc.status))
                return 0

    try:
        meters = parse_meters(data)
    except ApiError as exc:
        if args.json:
            print(json.dumps({"error": exc.message}))
            return 1
        emit(waybar_error(exc.message))
        return 0

    if args.json:
        emit(data, pretty=True)
        return 0

    if args.text:
        print(render_tooltip(data, meters, plan=plan))
        return 0

    output = {
        "text": render_text(meters, str(config.get("format") or DEFAULT_FORMAT), plan),
        "tooltip": render_tooltip(data, meters, plan=plan, stale_note=stale_note),
        "class": "stale" if stale_note else _class_for(meters),
        "alt": " / ".join(f"{m['pct']:.0f}%" for m in meters.values()),
    }
    emit(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
