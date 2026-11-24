# Contributing

Issues and pull requests are welcome. The tool's promise is narrow: a PASS means the listed checks held on a
copy, and a check that could not have failed proves nothing. Changes are judged against that.

## Ground rules

- **Never use production data in this repository.** No dumps, no logs and no names from a real database go
  into issues, tests, fixtures or examples. Tests build their own minimal schemas. The worked example uses
  Odoo demo data and synthetic records.
- **Copy-specific logic belongs in a gate file, not in the tool.** That covers your integrations'
  neutralization, your access decisions, your data fixes and your business checks.
- **Fail closed.** A missing input, an unreadable probe or an empty matrix is a FAIL, never a SKIP. A new
  SKIP needs a reason that the report prints.
- **Every new check ships with its tamper, or with a test that shows it FAILing.** When you fix a bug, run
  the new test once against the unfixed code and say in the pull request that it failed there.
- **Explanations stay mechanical.** A difference may pass only when the upgrade log, an OpenUpgrade
  `removed_data.md` or a listed rename accounts for it. A rule like "any row of model X may vanish" is not
  an explanation.

## Running the tests

```bash
REHEARSE_TEST_PG="host=127.0.0.1 user=postgres password=... dbname=postgres" bash tests/run-tests.sh
```

You need python3 with `psycopg2` and `PyYAML`, and `psql` on PATH. A skipped test fails the run.

For a change to the pipeline, also run a rehearsal on the demo database (README, "Worked example") with
`--cannot-pass-proof`. Put the report's verdict and stage table in the pull request.

## Style

- Bash: `set -uo pipefail`, functions with a one-line comment on what they return, `bash -n` clean.
- Python: standard library plus psycopg2 and PyYAML only. The tools run inside the official Odoo images.
- Output never prints a credential, a password hash or a record's field values. Use ids and counts.

## License

By contributing you agree that your contribution is licensed under AGPL-3.0-or-later.
