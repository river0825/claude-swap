"""Tests for the `cswap rules` subcommand."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

from claude_swap import cli


def _run(argv: list[str], capsys) -> tuple[int, str, str]:
    with patch("os.geteuid", return_value=1000, create=True), \
         patch.object(sys, "argv", ["claude-swap", "rules", *argv]):
        code = 0
        try:
            cli.main()
        except SystemExit as e:
            code = e.code or 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _write_rules(capsys, payload: str) -> Path:
    """Drop a rules.json in the backup root (creating it if this is a bare
    temp_home — `cswap rules` itself never writes, so nothing else makes it)."""
    code, out, _ = _run(["path"], capsys)
    assert code == 0
    path = Path(out.strip())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return path


def _seed_accounts(capsys) -> None:
    """Two managed accounts, so rule references have something to resolve to."""
    from claude_swap.switcher import ClaudeAccountSwitcher

    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher._init_sequence_file()
    data = switcher._get_sequence_data()
    for num, email in ((1, "a@example.com"), (2, "b@example.com")):
        data["accounts"][str(num)] = {
            "email": email,
            "uuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
    switcher._write_json(switcher.sequence_file, data)


OFFICE = """
{
  "rules": [
    // office hours only, on the work account
    { "name": "office-hours",
      "when": { "hours": "09:00-21:00", "days": "mon-fri" },
      "threshold": 80,
      "primary": 2,
      "pool": [2, 1] },

    { "name": "off-hours",
      "when": { "hours": "21:00-09:00" },
      "switch": false }
  ]
}
"""


class TestNoRules:
    def test_reports_no_rules(self, temp_home, capsys):
        code, out, _ = _run([], capsys)
        assert code == 0
        assert "No rules configured" in out

    def test_path_prints_the_location(self, temp_home, capsys):
        code, out, _ = _run(["path"], capsys)
        assert code == 0
        assert out.strip().endswith("rules.json")

    def test_json_with_no_rules(self, temp_home, capsys):
        code, out, _ = _run(["--json"], capsys)
        assert code == 0
        payload = json.loads(out)
        assert payload["rules"] == []
        assert payload["activeRule"] is None


class TestShow:
    def test_lists_every_rule_with_resolved_accounts(self, temp_home, capsys):
        _seed_accounts(capsys)
        _write_rules(capsys, OFFICE)
        code, out, _ = _run([], capsys)
        assert code == 0
        assert "office-hours" in out and "off-hours" in out
        assert "09:00-21:00" in out
        assert "mon,tue,wed,thu,fri" in out
        # Slot number AND email, so a rule left pointing at the wrong slot
        # after a `cswap move` is visible at a glance.
        assert "2 (b@example.com)" in out
        assert "threshold 80" in out   # 10-wide label column
        assert "frozen" in out   # the off-hours rule's "switch": false

    def test_marks_the_active_rule(self, temp_home, capsys):
        _seed_accounts(capsys)
        # An all-day rule always matches, whatever time the suite runs at.
        _write_rules(
            capsys, json.dumps({"rules": [{"name": "always", "threshold": 75}]})
        )
        code, out, _ = _run([], capsys)
        assert code == 0
        assert "active now" in out
        assert "rule always" in out and "75%" in out

    def test_reports_when_nothing_matches(self, temp_home, capsys):
        _seed_accounts(capsys)
        # A one-minute window: matching would need the suite to run in it.
        _write_rules(
            capsys,
            json.dumps({"rules": [{
                "name": "narrow", "when": {"hours": "03:00-03:01"},
            }]}),
        )
        code, out, _ = _run([], capsys)
        assert code == 0
        if "active now" not in out:
            assert "No rule matches right now" in out

    def test_json_shape(self, temp_home, capsys):
        _seed_accounts(capsys)
        _write_rules(capsys, OFFICE)
        code, out, _ = _run(["--json"], capsys)
        assert code == 0
        payload = json.loads(out)
        office = payload["rules"][0]
        assert office["name"] == "office-hours"
        assert office["hours"] == "09:00-21:00"
        assert office["primary"] == "2"
        assert office["pool"] == ["1", "2"]
        assert office["settings"] == {"threshold": 80.0}
        assert payload["rules"][1]["switch"] is False


class TestValidation:
    """`cswap rules` doubles as the validator, so it must exit non-zero."""

    def test_malformed_json_exits_1(self, temp_home, capsys):
        _write_rules(capsys, "{ nope")
        code, _, err = _run([], capsys)
        assert code == 1
        assert "not valid JSON" in err

    def test_unknown_account_exits_1(self, temp_home, capsys):
        _seed_accounts(capsys)
        _write_rules(
            capsys, json.dumps({"rules": [{"name": "r", "primary": 9}]})
        )
        code, _, err = _run([], capsys)
        assert code == 1
        assert "primary" in err

    def test_removed_account_is_reported_by_name(self, temp_home, capsys):
        _seed_accounts(capsys)
        _write_rules(
            capsys, json.dumps({"rules": [{"name": "office", "pool": [1, 7]}]})
        )
        code, _, err = _run([], capsys)
        assert code == 1
        assert "rule 'office'" in err

    def test_error_is_json_when_asked(self, temp_home, capsys):
        _write_rules(capsys, "{ nope")
        code, out, _ = _run(["--json"], capsys)
        assert code == 1
        assert "error" in json.loads(out)
