# Sonar Security Gate Fix

## Intent

Resolve PR #26's failing SonarCloud Quality Gate by addressing the two new
`pythonsecurity:S8705` findings without suppressing the rule.

## Findings

The gate fails only `new_security_rating`: actual `3`, threshold `1`. Sonar
reports command-argument injection at `fine-tuning/autotune.py`'s worker
`subprocess.run()` and `fine-tuning/dataset_generator/extractor.py`'s Git
subprocess wrapper. The worker command is built from validated paths, fixed
choices, and numeric options; the extractor validates revisions and passes
`--end-of-options`. The change should make these boundaries explicit and
prevent untrusted values from becoming executable options.

## Approaches

- **Validate and constrain subprocess arguments (selected):** preserve the
  current CLI/workflow, make each subprocess boundary accept only the
  expected argument shapes, and add regression tests for rejected hostile
  inputs. This both documents and enforces the security boundary.
- **Suppress/accept the Sonar findings:** smaller but does not add enforcement
  and leaves the gate dependent on a manual classification.

## Scope and constraints

- Limit changes to the two flagged subprocess paths and relevant tests.
- Do not alter benchmark behavior for valid arguments.
- Do not disable or suppress the Sonar rule.
- Verify with focused tests and the existing offline suite; Sonar's final
  result can only be confirmed after a new PR analysis.
