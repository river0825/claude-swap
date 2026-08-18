"""Scheduled auto-switch rules, from ``<backup_root>/rules.json``.

A rule scopes the auto-switch policy to a time window: which accounts may be
switched to, which one is preferred, and which ``autoswitch.*`` values apply
while the window is open. The first rule whose window contains "now" wins (like
firewall rules); when none match, the engine behaves exactly as it does with no
rules file at all.

The file is hand-edited and supports ``//`` line comments, so a rule can carry
its own reasoning. It is *read* here and never written — ``cswap config``
remains the front door for the scalar settings a rule overlays.

**Parsing fails closed.** ``settings.py`` degrades a corrupt file to defaults
because a wrong threshold is a mild misbehaviour; here a wrong ``pool`` would
rotate onto accounts the user deliberately excluded, so every problem raises
``ConfigError`` and the engine refuses to switch until it is fixed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from claude_swap.exceptions import ClaudeSwitchError, ConfigError
from claude_swap.settings import SETTING_SPECS, AutoSwitchSettings, parse_setting_value

RULES_FILENAME = "rules.json"
RULES_SCHEMA_VERSION = 1

_DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_INDEX = {name: i for i, name in enumerate(_DAY_NAMES)}
ALL_DAYS = frozenset(range(7))

# Per-rule keys that overlay an AutoSwitchSettings field. Validated through
# that field's own SettingSpec, so a rule and `cswap config set` accept exactly
# the same values and cannot drift apart.
_OVERLAY_KEYS: dict[str, str] = {
    "threshold": "autoswitch.threshold",
    "strategy": "autoswitch.strategy",
    "cooldownSeconds": "autoswitch.cooldownSeconds",
    "hysteresisPct": "autoswitch.hysteresisPct",
}
# `model` is deliberately absent: it is fixed at engine construction and its
# derived state (the parsed model tuple, the poll-policy key, the one-shot typo
# guard) would all have to become per-tick for no practical gain.

_RULE_KEYS = {"name", "when", "switch", "primary", "pool"} | set(_OVERLAY_KEYS)
_WHEN_KEYS = {"hours", "days"}

_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")


def strip_json_comments(text: str) -> str:
    """Blank out ``//`` line comments that are outside string literals.

    Comments are overwritten with spaces rather than removed so byte offsets
    survive: a later ``json`` error still reports the line and column of the
    real offending character. String state is tracked (with escapes) because
    the naive regex version eats the ``//`` in any ``"https://..."`` value.

    Block comments are not supported — one comment syntax is enough, and
    ``//`` is the one every JSONC editor already highlights.
    """
    out = list(text)
    i, n = 0, len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
            continue
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class SwapRule:
    """One window of auto-switch policy.

    ``hours`` is ``(start, end)`` in minutes from midnight, wrapping when
    ``start > end`` (``21:00-09:00``); ``None`` means all day. ``days`` holds
    Monday-is-0 weekday indices. ``pool`` is the set of slot numbers the engine
    may switch *to* (``None`` = no restriction), ``primary`` the preferred slot,
    and ``overlay`` the ``AutoSwitchSettings`` fields this rule replaces.
    """

    name: str
    hours: tuple[int, int] | None = None
    days: frozenset[int] = ALL_DAYS
    switch: bool = True
    primary: str | None = None
    pool: frozenset[str] | None = None
    overlay: tuple[tuple[str, object], ...] = ()

    def matches(self, when: datetime) -> bool:
        """Is ``when`` (local, naive) inside this rule's window?

        ``days`` is checked against the weekday the clock reads, so a window
        wrapping midnight belongs to whichever day each half falls on: with
        ``21:00-09:00`` on ``mon-fri``, Friday 23:00 matches and Saturday 02:00
        does not. Predictable beats clever — a "the window started on an
        allowed day" reading would make membership depend on history.
        """
        if when.weekday() not in self.days:
            return False
        if self.hours is None:
            return True
        minutes = when.hour * 60 + when.minute
        start, end = self.hours
        if start < end:
            return start <= minutes < end
        return minutes >= start or minutes < end

    def allows(self, account_num: str) -> bool:
        """May the engine switch to this slot under this rule?"""
        return self.pool is None or str(account_num) in self.pool

    def apply(self, settings: AutoSwitchSettings) -> AutoSwitchSettings:
        """Overlay this rule's settings onto ``settings`` (a copy)."""
        if not self.overlay:
            return settings
        return replace(settings, **dict(self.overlay))


def rules_path(backup_root: Path) -> Path:
    return backup_root / RULES_FILENAME


def _fail(rule: str | None, message: str) -> ConfigError:
    where = f"rule {rule!r}: " if rule else ""
    return ConfigError(f"rules.json: {where}{message}")


def _parse_hhmm(value: str, rule: str) -> int:
    match = _HHMM.fullmatch(value.strip())
    if not match:
        raise _fail(rule, f"'{value}' is not a HH:MM time (00:00-23:59)")
    return int(match.group(1)) * 60 + int(match.group(2))


def _parse_hours(value: object, rule: str) -> tuple[int, int]:
    if not isinstance(value, str) or value.count("-") != 1:
        raise _fail(rule, f"when.hours must look like '09:00-21:00', got {value!r}")
    start_text, end_text = value.split("-")
    start, end = _parse_hhmm(start_text, rule), _parse_hhmm(end_text, rule)
    if start == end:
        raise _fail(
            rule,
            f"when.hours '{value}' starts and ends at the same time; omit "
            "when.hours for an all-day rule",
        )
    return start, end


def _parse_day(token: str, rule: str) -> int:
    day = _DAY_INDEX.get(token)
    if day is None:
        raise _fail(
            rule, f"'{token}' is not a weekday; use {', '.join(_DAY_NAMES)}"
        )
    return day


def _parse_days(value: object, rule: str) -> frozenset[int]:
    """``"mon-fri"``, ``"sat,sun"``, ``"mon,wed,fri"``; ranges may wrap."""
    if not isinstance(value, str):
        raise _fail(rule, f"when.days must be a string like 'mon-fri', got {value!r}")
    days: set[int] = set()
    for token in value.lower().split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            first, _, last = token.partition("-")
            start, end = _parse_day(first.strip(), rule), _parse_day(last.strip(), rule)
            # Modular walk so 'fri-mon' means fri,sat,sun,mon rather than empty.
            days.update((start + step) % 7 for step in range((end - start) % 7 + 1))
        else:
            days.add(_parse_day(token, rule))
    if not days:
        raise _fail(rule, "when.days is empty")
    return frozenset(days)


def _resolve_ref(
    value: object, rule: str, key: str, resolve: Callable[[str], str]
) -> str:
    """Resolve one account reference to a slot number.

    Slot numbers are the documented spelling — one email address can back two
    distinct accounts (a team plan and a personal plan), which is why an
    ambiguous email is a hard error in ``resolve_account`` and cannot be a key
    here. An unambiguous email or an alias still resolves, since everything
    goes through the same resolver the rest of the CLI uses.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _fail(rule, f"{key} must be an account number, got {value!r}")
    try:
        return str(resolve(str(value)))
    except ClaudeSwitchError as e:
        raise _fail(rule, f"{key} {value!r}: {e}") from e


def _parse_rule(entry: object, index: int, resolve: Callable[[str], str]) -> SwapRule:
    if not isinstance(entry, dict):
        raise _fail(None, f"rules[{index}] is not an object")
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _fail(None, f"rules[{index}] needs a non-empty 'name'")
    name = name.strip()

    unknown = set(entry) - _RULE_KEYS
    if unknown:
        raise _fail(
            name,
            f"unknown key(s) {', '.join(sorted(unknown))}; "
            f"valid keys: {', '.join(sorted(_RULE_KEYS))}",
        )

    hours: tuple[int, int] | None = None
    days = ALL_DAYS
    when = entry.get("when", {})
    if when is not None:
        if not isinstance(when, dict):
            raise _fail(name, f"'when' must be an object, got {when!r}")
        unknown_when = set(when) - _WHEN_KEYS
        if unknown_when:
            raise _fail(
                name,
                f"unknown when key(s) {', '.join(sorted(unknown_when))}; "
                f"valid keys: {', '.join(sorted(_WHEN_KEYS))}",
            )
        if "hours" in when:
            hours = _parse_hours(when["hours"], name)
        if "days" in when:
            days = _parse_days(when["days"], name)

    switch = entry.get("switch", True)
    if not isinstance(switch, bool):
        raise _fail(name, f"'switch' must be true or false, got {switch!r}")

    pool: frozenset[str] | None = None
    if "pool" in entry:
        raw_pool = entry["pool"]
        if not isinstance(raw_pool, list) or not raw_pool:
            raise _fail(name, "'pool' must be a non-empty list of account numbers")
        pool = frozenset(
            _resolve_ref(item, name, "pool entry", resolve) for item in raw_pool
        )

    primary: str | None = None
    if entry.get("primary") is not None:
        primary = _resolve_ref(entry["primary"], name, "primary", resolve)
        if pool is not None and primary not in pool:
            raise _fail(
                name,
                f"primary account {primary} is not in this rule's pool; add it "
                "or drop the pool",
            )

    overlay: list[tuple[str, object]] = []
    for key, dotted in _OVERLAY_KEYS.items():
        if key not in entry:
            continue
        spec = SETTING_SPECS[dotted]
        try:
            # Through the same strict parser `cswap config set` uses: one
            # source of truth for bounds and choices. It speaks strings, and a
            # JSON number arrives as int/float, so normalise first.
            value = parse_setting_value(spec, _as_setting_text(entry[key]))
        except ConfigError as e:
            raise _fail(name, str(e)) from e
        overlay.append((spec.field, value))

    return SwapRule(
        name=name,
        hours=hours,
        days=days,
        switch=switch,
        primary=primary,
        pool=pool,
        overlay=tuple(overlay),
    )


def _as_setting_text(value: object) -> str:
    """Render a JSON scalar the way ``parse_setting_value`` expects it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def load_rules(
    backup_root: Path, resolve: Callable[[str], str]
) -> tuple[SwapRule, ...]:
    """Parse ``rules.json``; a missing file means "no rules" (``()``).

    ``resolve`` maps an account reference to a slot number — normally
    ``lambda ref: switcher.resolve_account(ref)[0]``. Every other problem
    raises :class:`ConfigError`; see the module docstring for why this fails
    closed where ``settings.py`` fails open.
    """
    path = rules_path(backup_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"could not read {path}: {e}") from e
    if not text.strip():
        return ()
    try:
        raw = json.loads(strip_json_comments(text))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON ({e})") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a JSON object with a 'rules' list")
    entries = raw.get("rules", [])
    if not isinstance(entries, list):
        raise ConfigError(f"{path}: 'rules' must be a list")

    rules: list[SwapRule] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        rule = _parse_rule(entry, index, resolve)
        if rule.name in seen:
            raise _fail(rule.name, "duplicate rule name")
        seen.add(rule.name)
        rules.append(rule)
    return tuple(rules)


def active_rule(rules: tuple[SwapRule, ...], when: datetime) -> SwapRule | None:
    """The first rule whose window contains ``when``, or None."""
    for rule in rules:
        if rule.matches(when):
            return rule
    return None


def seconds_to_next_boundary(
    rules: tuple[SwapRule, ...], when: datetime
) -> float | None:
    """Seconds until the next moment the active rule could change.

    The engine's sleep is clamped to this so a freeze window (or a long
    exhausted-fleet wait) cannot sleep straight through 09:00. Edges are every
    rule's window start and end, plus midnight when any rule filters by day.
    """
    marks = {mark for rule in rules if rule.hours for mark in rule.hours}
    if any(rule.days != ALL_DAYS for rule in rules):
        marks.add(0)
    if not marks:
        return None
    now = when.hour * 3600 + when.minute * 60 + when.second
    day = 24 * 3600
    ahead = [mark * 60 - now for mark in sorted(marks) if mark * 60 > now]
    return float(ahead[0]) if ahead else float(day - now + min(marks) * 60)


def describe_hours(rule: SwapRule) -> str:
    """``"09:00-21:00"`` / ``"all day"`` — shared by the CLI and events."""
    if rule.hours is None:
        return "all day"
    start, end = rule.hours
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"


def describe_days(rule: SwapRule) -> str:
    """``"mon-fri"`` collapsed back to a compact human string."""
    if rule.days == ALL_DAYS:
        return "every day"
    return ",".join(_DAY_NAMES[d] for d in sorted(rule.days))
