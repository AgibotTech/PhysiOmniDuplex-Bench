# Contributing

Thanks for your interest in PhysiOmniDuplex-Bench. Issues and pull requests are welcome.

## Development workflow

1. Fork the repository and create a branch: `git checkout -b feat/<short-description>`.
2. Install dependencies: `pip install -r requirements-dev.txt` (Python 3.10+, `ffmpeg` on `PATH`).
3. Before submitting, run the offline checks:

   ```bash
   pytest -q                        # no network, no credentials; model calls are stubbed
   python3 -m agibot.checks         # manifest / CLI / schema consistency, no network
   ```

4. If you changed a `capability.json`, regenerate the catalog and commit the result:

   ```bash
   python3 -m agibot.catalog export   # writes data/catalog/ and docs/generated/
   ```

5. Push and open a pull request.

## Ground rules

- **Never commit credentials or private endpoints.** Keys go in `.env` (git-ignored);
  `.env.example` keeps empty values and `<...>` placeholders only.
- **Tests must stay offline.** Stub sessions and clients inside the test (monkeypatch / fake
  objects); do not add tests that call a real service or the judge.
- **Changing a metric or rubric changes the ruler.** Bump the corresponding version
  (e.g. `RUBRIC_VERSION` / per-rubric overrides, cue-window version) and update the metric
  definition in `docs/implementations/` together with the code and its tests.
- **Do not average across categories.** Reports stay per task, subset, rubric and system.
- **New CLI options are declared in `capability.json`**; `bench_cli.py` is
  generated from it.
- When documentation and code disagree, the code (and `SKILL.md` / `capability.json`) is
  authoritative — fix the documentation in the same change.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/): `feat: ...`, `fix: ...`,
`docs: ...`, `test: ...`, `chore: ...`. Keep one logical change per pull request and reference the
related issue (`Closes #123`).

## License of contributions

By submitting a contribution you agree that it is licensed under the
[Apache License 2.0](LICENSE), the license of this project.
