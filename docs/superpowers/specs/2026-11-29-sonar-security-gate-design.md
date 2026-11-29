# Sonar Security Gate Fix

## Intent

Resolve PR #26's failing SonarCloud Quality Gate by addressing the two new
`pythonsecurity:S8705` findings without suppressing the rule.

## Findings

The gate fails only `new_security_rating`: actual `3`, threshold `1`. Sonar
reports command-argument injection at `fine-tuning/autotune.py`'s worker
`subprocess.run()` and `fine-tuning/dataset_generator/extractor.py`'s Git
subprocess wrapper. After the first fix, Sonar still reports both sinks on the
new PR head: the CLI-derived values remain in the subprocess argument vectors,
and the analyzer does not recognize the custom validation as removing the
taint.

## Approaches

- **Move CLI-derived values out of argv (selected):** invoke the autotune
  worker with a fixed argument vector and send its validated configuration as
  JSON over stdin; resolve the Git revision through `git cat-file
  --batch-check` using stdin and set the repository through `cwd`. Keep strict
  input checks and use fixed Git operations for the resulting validated
  object IDs. This removes the user-controlled argument flow that S8705
  flags.
- **Keep argv and rewrite validation to match the analyzer:** smaller surface
  change, but the existing validation already failed to clear these findings,
  and strict character allowlists can reject valid paths/refs.
- **Suppress/accept the findings:** not selected; it does not alter the
  command boundary and conflicts with the requested code-level remediation.

## Scope and constraints

- Limit changes to the two flagged subprocess paths and relevant tests.
- Do not alter benchmark behavior for valid arguments.
- Do not disable or suppress the Sonar rule.
- Do not place CLI-derived paths, task values, numeric settings, or revision
  strings in subprocess argv.
- Verify with focused tests and the existing offline suite; Sonar's final
  result can only be confirmed after a new PR analysis.
