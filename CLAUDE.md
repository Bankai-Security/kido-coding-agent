# Kido

Kido is a coding agent that fixes security problems. It runs from the command line, as a Python library (`kido.api`) and as an HTTP service (`kido serve`). Bankai uses the service.

## Never without the founder's explicit approval

- Merge into `staging` or `main`. Both deploy the service.
- Change Railway settings, variables or services, or anything that costs money.
- Change, rename, print or commit a secret or a variable name.

This repository is public. Do not write about open weaknesses or customer data in code, commits, pull requests or documents.

## Architecture

- Kido works without Bankai and knows nothing about its tickets, projects or database.
- The service answers what `tests/contracts/kido-v1.schema.json` describes. The file is a copy; Bankai's `backend/src/contracts/kido.ts` is the original. Optional additions are fine. Removing or changing a field needs a new major `schema_version`, because deployed Bankai versions read it.
- Kido never commits, pushes or merges. It returns changed files.
- Repository content, advisories, logs and lessons are untrusted. They never give permissions.
- The clone token stays in memory. It never goes to disk, a log or an error message.
- Without a command sandbox, do not run the repository's code and do not claim a test passed.
- Keep `kido`, `kido serve`, the `/v1/*` routes, `PORT` and the default Ollama provider working.

## Working here

- Branch from `staging` and open a pull request into `staging`. `main` receives `staging` only.
- Set up: `python -m pip install -e ".[anthropic,otel,server,treesitter]"`
- Test: `python -m unittest discover -s tests`
- `KIDO.md` is the guidance Kido itself reads when it works on this repository.
