# Contributing

Sidewit is licensed under Apache-2.0. Contributions should preserve the boundary between
proposing an Operation and executing it in the calling application.

## Development checks

You need Docker for backend checks and Node.js 24 LTS with npm for frontend checks.
`frontend/.nvmrc` pins Node 24 (`nvm use` / `fnm use` in `frontend/`; CI reads the same
file), and `npm ci` refuses other major versions. Node 25+ enables Web Storage by default, and
its global `localStorage` shadows jsdom's in the tests. The check runs on install only: after
switching Node versions, run `npm ci` again. From the repository root:

```bash
bash scripts/check-backend.sh
(cd frontend && npm ci && npm run check)
(cd frontend && npm audit --audit-level=high)
```

The backend script runs Ruff and pytest in Docker. It starts and removes a temporary
PostgreSQL instance for validator parity tests; the product itself needs no database.
The temporary database volume and network are removed on exit; `sidewit-backend-venv` is
retained as a dependency cache between checks.
It also builds the Python wheel and renders all three generation prompts directly from that
artifact to catch missing package resources.
Tests use temporary data directories and provider fixtures, not real LLM keys.
Arguments go to pytest unchanged, relative to `backend/`:
`bash scripts/check-backend.sh tests/test_eval_cli.py -k "report or provider"`. A single
argument is split on whitespace, so the one-string form `"tests/a.py tests/b.py -x"` also
works; no shell runs on the arguments, so globs are not expanded.
Frontend checks run Prettier, ESLint, Vitest, TypeScript and the Vite build.

When changing `docker-compose.yml`, a Dockerfile or `frontend/nginx/`, also run
`bash scripts/check-deploy.sh`. It builds both images, starts them as a separate Compose
project (its own network prefix, ports and temporary data directory; your `.env` is not read)
and checks health checks, restart policies, the non-root API and web users, data file owner
and modes, per-client
sign-in limits through the proxy, and web caching, compression and security headers. It
removes its containers, network and images on exit.
The [CI workflow](.github/workflows/checks.yml) also builds both Docker images and rejects
high/critical npm advisories, including development dependencies. Dependency audits use the
registry's current advisories, so rerun them when updating a release candidate's lockfiles.

## Language

Write documentation, specifications, code comments, prompt instructions and UI guidance in
English. Maintain one English version of each document rather than parallel translations.
Preserve original-language example questions, sample data, fixture descriptions, test inputs
and expected values when their wording matters. Do not translate API field names, identifiers,
SQL or literal values as part of a documentation-language change.
When translating headings, update links to their section anchors. Keep language-only changes
separate from functional changes.

## Pull requests

- Keep each change focused and explain the user-visible problem, behavior and validation.
- Add a regression test for behavior changes. Update the [specification](docs/SPEC.md) when
  changing contracts, and user-facing documentation when usage changes.
- Keep provider-specific response formats inside provider adapters. Unsupported required
  validation must not silently pass.
- Write PR titles and commit messages in English using `<type>: <description>`, for example
  `fix: reject conflicting Tool updates`. Use `feat`, `fix`, `docs`, `refactor`, `test` or `chore`.
- Fill in the [PR template](.github/pull_request_template.md) with a summary, validation results
  and any breaking changes. Write `None` when there are no breaking changes.
- Do not commit credentials, `.env`, user data, private logs, backups or internal review records.

Discuss new Operation types or changes to storage and execution boundaries before implementing
large changes. Use synthetic data in examples and reproductions.

## Real-provider evaluation

Real evaluations are separate from automated tests. They send fixture Contexts and questions
to the configured provider and incur API charges. Use only data you are authorized to send;
never run them automatically for untrusted pull requests.

Locally, `bash scripts/run-eval.sh --suite <name> [--repeat N]` runs a suite in disposable
containers with the provider from `.env`. On GitHub, run the **Real-provider evaluation**
workflow (Actions → Run workflow; manual only) after adding `OPENAI_API_KEY` and/or
`GEMINI_API_KEY` as repository secrets: choose provider, model, suites and runs per case; the
job summary shows pass rates and the reports are kept as an artifact for 30 days. The
workflow runs on the selected branch's code, never on fork pull requests. It stops at the
first setup error (exit code 2), such as an API without a configured provider, instead of
running the remaining suites. Use `--repeat` of
3-5 before and after a prompt or model change: single runs hide cases that pass only
sometimes.

Follow the [evaluation guide](evals/README.md). Record the model, code revision, fixture and
prompt versions, pass/fail counts and failure explanations. Keep raw outputs outside version
control; share sanitized summaries when relevant. FakeProvider results verify pipeline
behavior, not model accuracy.

## Release checks

Before release, verify Context → Generate → Tool draft/save/invoke and the
`ok`, `ambiguous` and `unanswerable` paths with both OpenAI and Gemini. If either provider
has not been tested, record `Real LLM provider E2E has not been verified.` as a release blocker.
Publish known model failures with the release notes; do not present regression pass rates
as general accuracy. Confirm loopback defaults and credential/data exclusions in Git and
Docker build contexts.

To publish a release:

1. Set the version in `backend/pyproject.toml` and `frontend/package.json`, and date its
   CHANGELOG heading (`## X.Y.Z — YYYY-MM-DD`); merge that to `main`.
2. Switch to the merged commit and check it: `git switch main && git pull --ff-only`, then
   `bash scripts/check-release.sh vX.Y.Z`.
3. Tag it and push the tag: `git tag -a vX.Y.Z -m "Sidewit X.Y.Z" && git push origin vX.Y.Z`.

The tag runs `.github/workflows/release.yml`: it repeats the version check (the tagged commit
must be on `main`), runs the regular checks, builds both multi-architecture images before
pushing either to GHCR (`X.Y.Z` and `X.Y`, no `latest`) and creates the GitHub Release from the
CHANGELOG section. Never move a published tag; fix forward with a new patch version. Make the GHCR packages public after the
first release (package settings → visibility) so `docker compose pull` works without a login.

## Security issues

Follow the [security policy](SECURITY.md) rather than posting sensitive details in a public issue.
