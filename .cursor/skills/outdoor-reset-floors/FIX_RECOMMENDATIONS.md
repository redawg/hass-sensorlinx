# Outdoor Reset / Floors — Fix Recommendations (review before apply)

Live baseline: HA `0.1.86` / `9f4570b`, outdoor ~48°F, outdoor-reset **on**,
supply-water reset **off**, tankless ~132°F vs curve ~105°F.

## P0 — Supply water reset is off the curve — DONE in 0.1.87

**Was:** supply reset off; tankless ~132°F vs curve ~105°F.

**Shipped:** default+persist `supply_control_enabled`; RestoreEntity; auto-enable
after 3 off-curve cycles while OR on; force tankless setpoint + notification;
curve via `or_policy.lerp_supply_water`.

## P0 — Living bias (−9) saturates the 80°F probe cap

**Symptom:** Day target 75 + bias −9 ⇒ probe setpoint wants 84, capped at 80.
Climate shows SP 80 / cur ~81 → **idle** even when true floor ~72 < 75.

**Recommended fix (pick one after review):**
- **A (preferred):** Reduce living bias toward −5 (or calibrate sensor) so
  `target − bias ≤ 79`.
- **B:** Cap true target when bias is large: `true_max = floor_max + bias`
  and surface that in the number entity / UI.
- **C:** Drive safety + idle decisions on **effective** floor only (already
  mostly true) and command probe SP without fighting when cur > SP but
  effective < target (needs thermostat-side hold logic — riskier).

## P1 — Night / morning targets drifted from policy

**Policy (skill):** night ~70–71, morning wake ~72, day baseline ~73.
**Live:** night targets 73, morning wake **77**, living day 75, laundry day 77.

**Recommended fix:**
1. Reset HA numbers: night 71 (or 70), morning wake 72, day floors 73
   (living may stay 75 only if bias is fixed).
2. Code: clamp morning wake ≤ day target; reject wake > day + 1.

## P1 — Overnight heat↔off flaps were not WWSD

History at outdoor ~50–53°F (well below restart) still showed synchronized
zone offs. Living logbook later tied flips to `domain=automation`. WWSD
deadband/latch is necessary but **not** the overnight root cause.

**Recommended fix:**
1. Identify HA automations that call `climate.turn_off` / away on radiant
   entities; disable or scope them.
2. Add OR attribute `last_shutdown_reason` (`wwsd` | `floor_cap` | `openings` |
   `external`) for each zone.
3. Healthcheck alert if >N off/on cycles per hour while outdoor < WWSD−deadband.

## P2 — Config entry options look empty — partially addressed in 0.1.87

Supply control now always writes `supply_control_enabled` (+ entity id).
WWSD latch / trim / bias still need a follow-up if options stay empty after
deploy; verify with a restart once 0.1.87 is on HA.

## P2 — Wire production to `or_policy.py` — DONE (supply + WWSD) in 0.1.87

`outdoor_reset._compute_supply_water_temp` → `or_policy.lerp_supply_water`;
`is_zone_shutdown` → `or_policy.wwsd_latch_step`. Supply switch also persists
`supply_control_enabled` into entry options (addresses empty-options wipe).

## Test harness (built)

| Piece | Path | Purpose |
|-------|------|---------|
| Policy math | `custom_components/sensorlinx/or_policy.py` | Shared pure functions |
| Unit tests | `tests/test_or_policy.py` | WWSD latch, supply curve, bias/cap |
| Live check | `.cursor/skills/outdoor-reset-floors/scripts/or_healthcheck.py` | PASS/FAIL vs Forest HA |

```bat
python -m pytest tests/test_or_policy.py -q
set HA_TOKEN=...
python .cursor/skills/outdoor-reset-floors/scripts/or_healthcheck.py
```

Do **not** apply production patches until the choices above are reviewed.
