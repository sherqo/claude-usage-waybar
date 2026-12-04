# Claude Usage Waybar

Show your Claude subscription usage (Pro / Max) in Waybar. The bar displays
your 5-hour session percentage; hover to see the 5-hour and weekly limits,
reset times, any model-specific weekly limits, and what used your week.

```
CC 6%
```

Hover:

```
Claude Pro
5 hours    5.9%   resets in 4h 1m (Sat 02:30)
Weekly    22.0%   resets in 1d 13h (Sun 12:00)
This week: Claude Code 22%
```

## Install

Requires Python 3.10+ and a Claude Code login (`claude`, then `/login`).
No API key or extra Python packages are needed.

The install command copies the script to `~/bin/ccu` and makes it executable.

```sh
git clone https://github.com/sherqo/claude-usage-waybar.git
cd claude-usage-waybar
mkdir -p ~/bin
install -m 755 ccu.py ~/bin/ccu
```

In `~/.config/waybar/config.jsonc`, add `"custom/claude-usage"` to your
existing `modules-left` array, then add this module entry:

```jsonc
"custom/claude-usage": {
  "format": "{}",
  "exec": "~/bin/ccu",
  "return-type": "json",
  "interval": 60,
  "on-click": "xdg-open https://claude.ai/settings/usage"
}
```

No CSS changes are needed. Reload Waybar to apply the config.

## How it works

The module reads the OAuth token from Claude Code's login
(`~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR`) and asks Anthropic's
usage endpoint for your plan limits. Results are cached for 60 seconds.

The token is only read. It is never refreshed or rewritten, so the module
can't log Claude Code out. Claude Code refreshes the token whenever you use
it. If the token has expired, the bar keeps showing the last data with a
warning in the tooltip until you run `claude` again.

## Options

```
ccu              Waybar JSON (default)
ccu --text       human-readable summary
ccu --json       raw usage response
ccu --refresh    skip the cache
ccu --debug      log credential attempts to stderr
ccu --format '{fiveHour_pct}% / {week_pct}%'
```

Template fields: `fiveHour_*`, `week_*`, `opus_*`, `sonnet_*` with suffixes
`_pct`, `_pct1`, `_reset`; plus `plan`, `worst_pct`, `worst_window`.

Optional config at `~/.config/claude-usage/config.json`:

```json
{ "format": "CC {fiveHour_pct}%", "cache_ttl": 60, "timeout": 10 }
```

Waybar classes: `low`, `medium` (50%+), `high` (80%+), `critical` (100% or
error), `stale`.
