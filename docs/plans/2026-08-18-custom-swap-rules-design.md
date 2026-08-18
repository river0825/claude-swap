# Custom swap rules — design & implementation plan

Branch: `feat/custom-swap-rules`
Date: 2026-08-18

## Goal

Let a user express a *scheduled, account-scoped* auto-switch policy instead of one
global set of knobs. Motivating example:

> 9am–9pm, only rotate between two named accounts at an 80% threshold, with
> account 3 as the main force; fall back when it is at its limit and return to
> it immediately once it resets. Different behaviour out of office hours.

## What already exists (not rebuilt)

| Ask | Existing feature |
|---|---|
| 80% threshold | `cswap config set autoswitch.threshold 80` |
| Restrict rotation to named accounts | `cswap disable <others>` — skipped by auto-switch and every strategy, still manually switchable |
| Prefer a soon-resetting account | `autoswitch.strategy consume-first` |

Genuinely new: **time windows**, and **a primary account with return-home**.
`disable` is a global on/off, not a per-window pool, and nothing today prefers a
designated account or moves *back* to one.

## 1. Config model — `<backup_root>/rules.json`

Hand-edited, with `//` line comments allowed so a rule can carry its own
reasoning. A list, so it cannot live in the `cswap config` scalar registry
(`SETTING_SPECS`), and a separate file keeps `settings.json`'s round-trip
guarantees intact.

```jsonc
{
  "schemaVersion": 1,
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
```

### Semantics

- **First matching rule wins**, top to bottom, like firewall rules. No match →
  today's plain `settings.json` behaviour, unchanged.
- A rule **overlays** `settings.json`; omitted fields inherit. `threshold: 80`
  in a rule is exactly `autoswitch.threshold 80`, scoped to a window.
- `when.hours` — local wall clock, wraps past midnight (`21:00-09:00` valid).
  `when.days` optional (`mon-fri`, `sat,sun`, `mon,wed,fri`); omitted = daily.
- `pool` — accounts the engine may switch **to**. Restricts *targets only*: it
  never yanks you off an account you picked by hand. That matches how
  `_no_return_account` already scopes itself to the engine's own landing.
- `primary` — the "main force". Two effects: sorts first among candidates, and
  triggers a switch back once it recovers (§2).
- **Accounts are named by slot number** in `pool` and `primary` — the canonical
  spelling, accepted as an int or a string. Email is *not* a usable key: one
  address can back two distinct accounts (a team plan and a personal plan), and
  `switcher.resolve_account` already treats an ambiguous email as a hard error
  rather than prompting. Everything still goes through `resolve_account`, so an
  unambiguous email or an alias also resolves — but the docs, the examples and
  `cswap rules` output all use numbers.
- Slot numbers are reassigned by `cswap move`, so a rule can silently start
  governing a different account after a shuffle. Two mitigations, no new
  identifier: `cswap rules` prints each reference as `3 (river@example.com)` so
  drift is visible at a glance, and `cswap move` warns when either slot it
  touches is named by a rule. An alias is the stable-and-unambiguous option for
  anyone who wants one (aliases travel with the account record, not the slot),
  which is why alias stays accepted.
- `switch: false` — freeze window: keep polling, never switch.
- Per-rule overridable: `threshold`, `strategy`, `cooldownSeconds`,
  `hysteresisPct`.
- `//` line comments are blanked out (replaced with spaces, so `json`'s error
  line/column still points at the real offending character) by a small
  string-aware scanner rather than a regex, which would eat the `//` in any
  `"https://..."`. Block comments are not supported.
- **Not** overridable: `model`. `autoswitch.model` is fixed at engine
  construction and its derived state (`self._models`, the poll-policy key,
  `_model_check_done`) would all have to become per-tick for no real gain.

### Failure mode: fail closed

Unlike `settings.json` (missing/corrupt → defaults + warning), a malformed
`rules.json` is a **loud error and the engine refuses to switch**. Silently
ignoring a broken `pool` would rotate onto accounts the user excluded.
`cswap rules` and `cswap auto` both report the parse error; `cswap auto --once`
exits 1.

## 2. Engine semantics

### Effective settings per tick

`_tick_inner` opens with `settings = self.settings`. It becomes
`settings, rule = self._effective(now)` — the active rule overlaid onto frozen
settings. Everything downstream already reads `settings.*`, so threshold,
cooldown, hysteresis and strategy become window-scoped for free.

Threshold feeds the poll planner via `switcher.set_poll_policy_inputs`. Reuse
the existing `apply_threshold()` path when the effective threshold changes at a
rule boundary, so poll plans are keyed on the threshold actually deciding.

### Pool

One clause at the candidate census:

```python
candidates = [
    num for num in self.switcher.switchable_account_numbers()
    if num != current and num not in quarantined and rule.allows(num)
]
```

`disable` stays the global mechanism; `pool` is the per-window one. Both apply.

### `return-home` — the new trigger

Today the below-threshold branch returns `NO_ACTION` unless the strategy is
`consume-first`. It gains one leg:

```
utilization < threshold:
    primary set, not active, and primary recovered  -> trigger = "return-home"
    strategy != consume-first                       -> NO_ACTION below-threshold
    else                                            -> trigger = "consume-first"
```

"Recovered" = `headroom[primary]` is **known** and
`utilization(primary) < threshold - hysteresis_pct`. Unknown usage never
qualifies — same rule the rest of the engine follows.

That hysteresis is what makes "switch back immediately when it resets" safe: we
left the primary at ≥80%, so we only return below 70%. After a real window
rollover it reads near 0% and the return fires on the next tick; a primary
hovering at 79.9% never yanks us back.

Ranking: for `return-home` the ordered list is `[primary]` — nothing else is the
point. For every other trigger, promote `primary` to the front of `ordered` if
it survived ranking. A post-hoc promotion, so `_rank_candidates`' internals stay
untouched.

### Interaction with the anti-flap machinery — the load-bearing decision

`_no_return_account` bars returning to `lastSwitchFrom` while
`trigger in ("proactive", "consume-first")`. `return-home` is deliberately not
in that tuple, so **the bar does not apply to it**. This is the one place the
feature overrides existing protection, and it is safe for a different reason
than the bar's own release: the bar exists because burn on the *active* account
can fake a reason to move back (`_left_account_recovered`'s whole argument).
`return-home` reads the **primary's own headroom against a fixed threshold**,
never a comparison with the active — so active burn cannot manufacture it. The
primary really has to have gained quota.

`return-home` **does** respect `cooldown_seconds` (added to the cooldown-gated
trigger tuple and to `_perform`'s recheck). Genuine resets are hours apart, so a
5-minute floor never delays a real return, and it bounds churn if a user writes a
pathological rule.

### Boundary-aware sleep

`_next_delay` can return up to `MAX_SLEEP_S` (or `NO_RESET_FALLBACK_S` when
blocked) — a freeze window would overshoot 09:00. Clamp the delay to the next
rule boundary so the engine wakes when the window opens, ±one tick.

### Events (additive, per the documented JSON contract)

- `PollEvent` gains `rule` (active rule name, omitted when none).
- `NoSwitchEvent(reason="rule-freeze")` for a `switch: false` window.
- `SwitchEvent.trigger` gains `"return-home"`.
- `ConfigWarningEvent` / `ErrorEvent` for a malformed `rules.json`.

## 3. CLI

`cswap rules` — pre-dispatched like `config`/`auto`:

```
cswap rules              # every rule, which one governs now, effective settings
cswap rules path         # where rules.json lives
cswap rules --json
```

No separate `validate` verb: `cswap rules` already parses the file and exits 1
with the parse error, so it *is* the validator a pre-flight check would want.
No `set`/`add` verbs either — the file is the interface.

Each account reference prints as `3 (river@example.com)`, so a rule left
pointing at the wrong slot after a `cswap move` is visible at a glance. A
`cswap move` warning was considered and dropped as overdesign for what the
listing already shows.

## 4. Files

| File | Change | Lines |
|---|---|---|
| `src/claude_swap/rules.py` | **new** — `SwapRule`, `load_rules`, `active_rule`, `seconds_to_next_boundary`, `strip_json_comments` | 389 |
| `src/claude_swap/autoswitch.py` | `_effective`, `_home_return_due`, pool clause, `return-home` trigger, primary promotion, cooldown plumbing, `_respect_rule_boundary`, poll preference, `PollEvent.rule` | +292/-35 |
| `src/claude_swap/cli.py` | `_rules_command` + dispatch + help line | +148 |
| `README.md` | "Scheduled rules" section | +40 |
| `tests/test_rules.py` | **new** — comments, parsing, matching, overlay, boundaries (55 tests) | 346 |
| `tests/test_autoswitch.py` | windows, pool, freeze, fail-closed, return-home, boundary sleep (29 tests) | +375 |
| `tests/test_rules_cli.py` | **new** — listing, `--json`, exit codes (11 tests) | 180 |

## 5. Phases — all four shipped

Each phase ended green; `rules.py` is pure and landed first so the engine work
had something tested to sit on.

**✅ Phase 1 — `rules.py`, pure, no engine wiring.**
Parse and validate: unknown keys rejected, `hours` shape, midnight wrap, day
sets, duplicate names, unresolvable account references, out-of-range threshold
(reuse `SETTING_SPECS` bounds so rules and `config set` cannot drift).
`active_rule(now)`, `overlay(settings, rule) -> AutoSwitchSettings`,
`next_boundary(now)`.
*Tests:* references as int `3`, string `"3"`, alias and unambiguous email all
resolve to the same slot; an ambiguous email and an unknown reference both
raise; boundary times (08:59/09:00/20:59/21:00/21:00 wrap at 03:00), day
filtering across a week, empty/missing file → no rules, malformed → raises,
overlay leaves unspecified fields alone.

**✅ Phase 2 — engine: settings overlay + pool + freeze.**
Per-tick effective settings, `set_poll_policy_inputs` on threshold change, pool
filter at the census, `rule-freeze` NoSwitch, `_next_delay` boundary clamp,
fail-closed on parse error.
*Tests:* 80% threshold inside the window and 95% outside; a non-pool account is
never a target while staying manually switchable; freeze window emits
`rule-freeze` and never calls `switch_to`; clock crossing 09:00 shortens the
sleep; malformed file blocks switching.

**✅ Phase 3 — `return-home` + primary promotion.**
The new trigger, its hysteresis gate, exemption from `_no_return_account`,
cooldown participation, `[primary]` ordering, promotion elsewhere.
*Tests:* primary at 0% after reset and active at 30% → switches back; primary at
79% with an 80/10 rule → holds; primary usage unreadable → holds; cooldown
active → holds then fires; the reverse move is not barred by
`_no_return_account`; primary wins ranking among healthier peers on a normal
proactive switch.

**✅ Phase 4 — `cswap rules` CLI + README.**
*Tests:* `cswap rules` output shape (`3 (river@example.com)`), `--json`,
`validate` exit codes, a `rules.json` referencing a removed account, and
`cswap move` warning when it renumbers a slot a rule names.

### Two bugs the tests caught, worth recording

- The original `trigger = "consume-first"` line was a **fall-through**, not an
  `else`, so it silently overwrote `return-home` on every tick. Every
  return-home test failed with `trigger == "consume-first"` until it became an
  explicit `else`.
- `printer.warning()` *prints* and returns `None` — it is not a colorizer like
  `accent`/`muted`/`dimmed`. Interpolating it into an f-string emitted the text
  on its own line and then printed `switching None`.

## 6. Out of scope (say the word and they go in)

- Per-rule `model` — see §1.
- Explicit `tz` per rule (zoneinfo); local wall clock only, which handles DST.
- Rule editing verbs (`cswap rules add`), and a `cswap move` warning for rules
  naming a renumbered slot.
- TUI/menu-bar surfacing of the active rule beyond what the event stream carries.
- Date ranges / holiday calendars.
- Block (`/* */`) comments in `rules.json`.
- Polling an at-limit primary faster than the shared 429 budget allows, so a
  return lands within ~10 minutes of the reset rather than seconds.
