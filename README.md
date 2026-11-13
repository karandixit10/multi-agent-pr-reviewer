# Multi-agent PR Reviewer

A Python proof of concept for reviewing pull requests with specialized AI agents.

## Use case

Reduce manual review effort and identify actionable issues earlier. Security,
correctness, and test-coverage reviewers independently inspect a Git diff and
surrounding code. An editor consolidates their findings into a Markdown report.

## Planned workflow

1. Read a local Git diff and relevant source context.
2. Run three specialized reviewers concurrently with `asyncio`.
3. Validate structured findings with Pydantic.
4. Consolidate duplicate findings and filter unsupported claims.
5. Produce a report with file, line, severity, evidence, and suggested fix.

## Stack

Python 3.11+, Pydantic, asyncio, Git, and an LLM API (provider to be selected).

## Development

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
```

## Project structure

```text
src/pr_reviewer/
  __init__.py
  models.py          # Shared review finding schema
```

## Status

In progress. This repository contains the initial project scaffold and finding
schema. Agent execution, diff ingestion, and report generation are not implemented.

## Initial milestones

- [ ] Read local diffs and surrounding source without executing reviewed code.
- [ ] Add a configurable LLM provider and specialized reviewer prompts.
- [ ] Execute reviewers concurrently and consolidate their findings.
- [ ] Generate Markdown reports with source references.
- [ ] Evaluate valid findings and known-bug detection on labeled sample diffs.
- [ ] Add optional GitHub pull request integration.

Store API keys in environment variables; local `.env` files are ignored.
