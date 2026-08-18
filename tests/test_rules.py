"""Tests for scheduled auto-switch rules (rules.py)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from claude_swap.exceptions import AccountNotFoundError, ConfigError
from claude_swap.rules import (
    ALL_DAYS,
    SwapRule,
    active_rule,
    describe_days,
    describe_hours,
    load_rules,
    rules_path,
    seconds_to_next_boundary,
    strip_json_comments,
)
from claude_swap.settings import AutoSwitchSettings

# Slot numbers, plus one alias and one email, so resolution is exercised the
# way the engine will call it.
_ACCOUNTS = {
    "1": "1", "2": "2", "3": "3",
    "work": "3",
    "a@example.com": "1",
}


def _resolve(ref: str) -> str:
    try:
        return _ACCOUNTS[ref]
    except KeyError:
        raise AccountNotFoundError(f"No account found with identifier: {ref}") from None


def _write(root: Path, payload: str) -> Path:
    path = rules_path(root)
    path.write_text(payload, encoding="utf-8")
    return path


def _load(root: Path, payload: str):
    _write(root, payload)
    return load_rules(root, _resolve)


def _at(text: str) -> datetime:
    """Local naive datetime from 'YYYY-MM-DD HH:MM'."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


OFFICE = """
{
  // The motivating rule: office hours on the work account.
  "rules": [
    { "name": "office-hours",
      "when": { "hours": "09:00-21:00", "days": "mon-fri" },
      "threshold": 80,
      "primary": 3,
      "pool": [3, 1] },

    { "name": "off-hours",
      "when": { "hours": "21:00-09:00" },
      "threshold": 95,
      "switch": false }
  ]
}
"""


class TestStripJsonComments:
    def test_removes_line_comment(self):
        assert json.loads(strip_json_comments('{"a": 1} // trailing')) == {"a": 1}

    def test_leaves_urls_alone(self):
        text = '{"url": "https://example.com/x"} // gone'
        assert json.loads(strip_json_comments(text)) == {
            "url": "https://example.com/x"
        }

    def test_respects_escaped_quote_before_slashes(self):
        # The closing quote is escaped-quote-then-quote; a stripper that lost
        # string state here would eat the rest of the object.
        text = '{"a": "say \\"hi\\" //not-a-comment", "b": 2}'
        assert json.loads(strip_json_comments(text)) == {
            "a": 'say "hi" //not-a-comment',
            "b": 2,
        }

    def test_preserves_offsets_for_error_reporting(self):
        text = '{\n  // note\n  "a": oops\n}'
        stripped = strip_json_comments(text)
        assert len(stripped) == len(text)
        with pytest.raises(json.JSONDecodeError) as e:
            json.loads(stripped)
        assert e.value.lineno == 3  # the real offending line, not the comment


class TestLoading:
    def test_missing_file_is_no_rules(self, tmp_path: Path):
        assert load_rules(tmp_path, _resolve) == ()

    def test_empty_file_is_no_rules(self, tmp_path: Path):
        assert _load(tmp_path, "   \n") == ()

    def test_parses_the_office_example(self, tmp_path: Path):
        rules = _load(tmp_path, OFFICE)
        assert [r.name for r in rules] == ["office-hours", "off-hours"]
        office = rules[0]
        assert office.hours == (9 * 60, 21 * 60)
        assert office.days == frozenset({0, 1, 2, 3, 4})
        assert office.primary == "3"
        assert office.pool == frozenset({"3", "1"})
        assert dict(office.overlay) == {"threshold": 80.0}
        assert office.switch is True
        assert rules[1].switch is False

    @pytest.mark.parametrize("ref", [3, "3", "work"])
    def test_references_resolve_by_number_string_or_alias(self, tmp_path, ref):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "primary": ref}]}),
        )
        assert rules[0].primary == "3"

    def test_unambiguous_email_still_resolves(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "primary": "a@example.com"}]}),
        )
        assert rules[0].primary == "1"

    def test_unknown_account_raises(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="primary"):
            _load(tmp_path, json.dumps({"rules": [{"name": "r", "primary": 9}]}))

    def test_overlay_uses_the_config_bounds(self, tmp_path: Path):
        # 30 is below autoswitch.threshold's floor of 50 — the same message
        # `cswap config set` would give.
        with pytest.raises(ConfigError, match="between"):
            _load(tmp_path, json.dumps({"rules": [{"name": "r", "threshold": 30}]}))

    def test_all_overlay_keys_land_on_settings_fields(self, tmp_path: Path):
        rules = _load(tmp_path, json.dumps({"rules": [{
            "name": "r",
            "threshold": 85,
            "strategy": "consume-first",
            "cooldownSeconds": 30,
            "hysteresisPct": 5,
        }]}))
        merged = rules[0].apply(AutoSwitchSettings())
        assert merged.threshold == 85.0
        assert merged.strategy == "consume-first"
        assert merged.cooldown_seconds == 30.0
        assert merged.hysteresis_pct == 5.0

    def test_apply_leaves_unspecified_fields_alone(self, tmp_path: Path):
        base = AutoSwitchSettings(threshold=90.0, cooldown_seconds=42.0)
        rules = _load(tmp_path, json.dumps({"rules": [{"name": "r", "threshold": 80}]}))
        merged = rules[0].apply(base)
        assert merged.threshold == 80.0
        assert merged.cooldown_seconds == 42.0
        assert merged.interval_seconds == base.interval_seconds

    @pytest.mark.parametrize(
        "payload, match",
        [
            ("not json", "not valid JSON"),
            ("[]", "must be a JSON object"),
            ('{"rules": {}}', "must be a list"),
            ('{"rules": [[]]}', "not an object"),
            ('{"rules": [{}]}', "needs a non-empty 'name'"),
            ('{"rules": [{"name": "  "}]}', "needs a non-empty 'name'"),
            ('{"rules": [{"name": "r", "nope": 1}]}', "unknown key"),
            ('{"rules": [{"name": "r", "when": {"nope": 1}}]}', "unknown when key"),
            ('{"rules": [{"name": "r", "when": {"hours": "9-21"}}]}', "HH:MM"),
            ('{"rules": [{"name": "r", "when": {"hours": "25:00-09:00"}}]}', "HH:MM"),
            ('{"rules": [{"name": "r", "when": {"hours": "09:00"}}]}', "09:00-21:00"),
            (
                '{"rules": [{"name": "r", "when": {"hours": "09:00-09:00"}}]}',
                "same time",
            ),
            ('{"rules": [{"name": "r", "when": {"days": "funday"}}]}', "not a weekday"),
            ('{"rules": [{"name": "r", "switch": "no"}]}', "true or false"),
            ('{"rules": [{"name": "r", "pool": []}]}', "non-empty list"),
            ('{"rules": [{"name": "r", "pool": 3}]}', "non-empty list"),
            (
                '{"rules": [{"name": "r"}, {"name": "r"}]}',
                "duplicate rule name",
            ),
            (
                '{"rules": [{"name": "r", "primary": 2, "pool": [1]}]}',
                "not in this rule's pool",
            ),
        ],
    )
    def test_malformed_raises_config_error(self, tmp_path: Path, payload, match):
        with pytest.raises(ConfigError, match=match):
            _load(tmp_path, payload)

    def test_error_names_the_rule(self, tmp_path: Path):
        with pytest.raises(ConfigError, match="rule 'off-hours'"):
            _load(
                tmp_path,
                json.dumps({"rules": [
                    {"name": "office"},
                    {"name": "off-hours", "when": {"hours": "bad"}},
                ]}),
            )


class TestMatching:
    @pytest.mark.parametrize(
        "when, expected",
        [
            ("2026-08-17 08:59", "off-hours"),   # Monday, just before open
            ("2026-08-17 09:00", "office-hours"),
            ("2026-08-17 20:59", "office-hours"),
            ("2026-08-17 21:00", "off-hours"),
            ("2026-08-18 03:00", "off-hours"),   # Tuesday small hours (wrapped)
        ],
    )
    def test_office_example_windows(self, tmp_path: Path, when, expected):
        rules = _load(tmp_path, OFFICE)
        rule = active_rule(rules, _at(when))
        assert rule is not None and rule.name == expected

    def test_saturday_daytime_falls_through_to_default_behaviour(self, tmp_path: Path):
        # The office rule's days exclude Saturday and the off-hours window is
        # 21:00-09:00, so Saturday noon matches nothing -- plain settings.json
        # behaviour, which is the documented no-match outcome rather than a gap
        # to be papered over.
        assert active_rule(_load(tmp_path, OFFICE), _at("2026-08-22 12:00")) is None

    def test_no_rule_matches_returns_none(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [
                {"name": "r", "when": {"hours": "09:00-17:00", "days": "mon"}}
            ]}),
        )
        assert active_rule(rules, _at("2026-08-17 18:00")) is None

    def test_first_match_wins(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [
                {"name": "first", "when": {"hours": "09:00-21:00"}},
                {"name": "second", "when": {"hours": "10:00-12:00"}},
            ]}),
        )
        assert active_rule(rules, _at("2026-08-17 11:00")).name == "first"

    def test_all_day_rule_matches_any_time(self, tmp_path: Path):
        rules = _load(tmp_path, json.dumps({"rules": [{"name": "always"}]}))
        assert rules[0].hours is None and rules[0].days == ALL_DAYS
        assert active_rule(rules, _at("2026-08-17 03:33")).name == "always"

    def test_day_range_wraps(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "weekend", "when": {"days": "fri-mon"}}]}),
        )
        assert rules[0].days == frozenset({4, 5, 6, 0})

    def test_day_list(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "when": {"days": "sat,sun"}}]}),
        )
        assert rules[0].days == frozenset({5, 6})

    def test_wrapping_window_belongs_to_the_day_the_clock_reads(self, tmp_path: Path):
        # Documented in SwapRule.matches: Friday 23:00 is in, Saturday 02:00 is
        # not, even though it is the same night.
        rules = _load(
            tmp_path,
            json.dumps({"rules": [
                {"name": "nights", "when": {"hours": "21:00-09:00", "days": "mon-fri"}}
            ]}),
        )
        assert rules[0].matches(_at("2026-08-21 23:00")) is True   # Friday
        assert rules[0].matches(_at("2026-08-22 02:00")) is False  # Saturday


class TestPool:
    def test_allows_only_pool_members(self, tmp_path: Path):
        rule = _load(tmp_path, OFFICE)[0]
        assert rule.allows("3") and rule.allows("1")
        assert not rule.allows("2")

    def test_no_pool_allows_everything(self):
        assert SwapRule(name="r").allows("7")

    def test_allows_accepts_ints(self, tmp_path: Path):
        rule = _load(tmp_path, OFFICE)[0]
        assert rule.allows(3) and not rule.allows(2)


class TestBoundaries:
    def test_next_boundary_is_the_next_edge(self, tmp_path: Path):
        rules = _load(tmp_path, OFFICE)
        # 08:30 Monday → 09:00 is 30 minutes out.
        assert seconds_to_next_boundary(rules, _at("2026-08-17 08:30")) == 30 * 60

    def test_wraps_to_tomorrow(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "when": {"hours": "09:00-17:00"}}]}),
        )
        # 18:00 → next edge is tomorrow 09:00, 15 hours out.
        assert seconds_to_next_boundary(rules, _at("2026-08-17 18:00")) == 15 * 3600

    def test_day_only_rule_boundaries_at_midnight(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "when": {"days": "mon-fri"}}]}),
        )
        assert seconds_to_next_boundary(rules, _at("2026-08-17 23:00")) == 3600

    def test_no_rules_or_all_day_has_no_boundary(self, tmp_path: Path):
        assert seconds_to_next_boundary((), _at("2026-08-17 12:00")) is None
        rules = _load(tmp_path, json.dumps({"rules": [{"name": "always"}]}))
        assert seconds_to_next_boundary(rules, _at("2026-08-17 12:00")) is None

    def test_seconds_are_accounted_for(self, tmp_path: Path):
        rules = _load(
            tmp_path,
            json.dumps({"rules": [{"name": "r", "when": {"hours": "09:00-17:00"}}]}),
        )
        when = datetime(2026, 8, 17, 8, 59, 30)
        assert seconds_to_next_boundary(rules, when) == 30


class TestDescribe:
    def test_hours_and_days(self, tmp_path: Path):
        office, off = _load(tmp_path, OFFICE)
        assert describe_hours(office) == "09:00-21:00"
        assert describe_days(office) == "mon,tue,wed,thu,fri"
        assert describe_days(off) == "every day"
        assert describe_hours(SwapRule(name="r")) == "all day"
