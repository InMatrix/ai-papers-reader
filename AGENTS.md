# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

## Project Overview

AI Papers Reader is an AI agent that automatically generates weekly digests of AI papers from Hugging Face Daily Papers. It uses Google Gemini, DeepSeek, or Claude to filter and summarize papers based on customizable topics, publishing results to a static website via Netlify.

## Commands

### Setup
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# Edit .env with the API key for the provider in config.yaml.
```

### Run Full Pipeline
```bash
bash src/fetch_generate_publish.sh
```

### Run Tests
```bash
pytest
# Deeper deterministic property-based fuzzing (used in CI):
pytest --hypothesis-profile=ci
```

## Architecture

The pipeline flows: **Hugging Face API → Fetch → Filter/Summarize with LLM → Generate Markdown → Publish**

Key components in `src/`:
- `fetch_papers.py` - Fetches paper metadata from Hugging Face Daily Papers API
- `generate_report.py` - Uses the configured LLM provider to filter papers and generate summaries
- `llm_client.py` - Provider/model resolution, client creation (including Claude Workload Identity Federation in GitHub Actions), text generation, and Claude token usage with an estimated cost
- `pdf_preprocessor.py` - Resilient PDF downloading, text extraction, and size/section preprocessing
- `summarize_pdf.py` - Provider calls and markdown summary generation
- `json_to_markdown.py` - Converts JSON reports to markdown for web publishing
- `fetch_generate_publish.sh` - Orchestrates the entire pipeline

Data flow:
- `paper_data/` - Raw paper metadata (JSON) and processing status
- `docs/` - Generated markdown reports (published to Netlify)
- `prompts/recommend_papers.txt` - Prompt template controlling paper selection and summarization

## Configuration

- **Topics/Filtering**: Edit `prompts/recommend_papers.txt` to customize which papers are selected
- **LLM**: `config.yaml` currently selects `claude` with `claude-haiku-5-5`; the supported provider defaults are `gemini` with `gemini-flash-latest`, `deepseek` with `deepseek-v4-flash`, and `claude` with `claude-haiku-5-5`. CLI flags can override them for one run
- **API Key**: `.env` (git-ignored) stores `GOOGLE_API_KEY`, `DEEPSEEK_API_KEY`, and/or `ANTHROPIC_API_KEY` for local runs (`ant auth login` also works for Claude)
- **PDF limits**: `config.yaml` controls `llm_timeout_seconds`, the PDF `max_pages`, `max_bytes`, download timeouts/retries, and section-aware extraction/page backtracking before configurable References/Bibliography headings for oversized PDFs. Claude always receives only the main text, through the page with the References heading, regardless of size. On every provider, a paper whose main text exceeds `max_main_text_pages` is summarized from an excerpt, its first pages plus its last `main_text_tail_pages`, with a note below the summary's title
- **Python Version**: 3.12

## Testing

- **Prefer Hypothesis property-based tests** (`src/test_properties_*.py`) for pure transformations, parsing/formatting, PDF preprocessing, filtering, accounting, and stateful workflows (`RuleBasedStateMachine`).
- **Choose real properties over mirrored oracles:** favor round-trips, idempotence, commutativity/invariance, structural induction, postcondition/maximality checks, and genuinely simpler in-memory models. Avoid writing "oracles" that re-implement the same logic or read the same production constants (e.g., `CLAUDE_PRICES`).
- **Keep example-based unit tests** (`src/test_<module>.py`) for SDK/HTTP wire contracts, hardcoded constant locks (e.g., list prices), concrete bug-repro regressions (e.g., pypdf indirect `/MediaBox` links), and CLI/shell wiring.
- Hypothesis profiles (`fast`, `default`, `ci`) are configured in `src/conftest.py`; CI runs `pytest --hypothesis-profile=ci` via `.github/workflows/tests.yml`.

## CI/CD

GitHub Actions workflows in `.github/workflows/`:
- `tests.yml` - Runs `pytest --hypothesis-profile=ci` on pushes to `main` and pull requests
- `fetch_generate_publish.yml` - Weekly automation (Fridays at 12:00 UTC / 20:00 Beijing time)
- `retrigger_reports.yml` - Manual trigger to retry failed paper processing

Both pipeline workflows use the provider and model committed in `config.yaml`. Gemini and DeepSeek use the corresponding repository secret. Claude uses Workload Identity Federation instead: the jobs grant `id-token: write` and set the non-secret `ANTHROPIC_*` IDs, and `llm_client.py` fetches a fresh GitHub OIDC token for every token exchange because each token expires in about five minutes and can be exchanged only once.

A run is marked as failed when a pipeline step fails or a paper cannot be summarized (`generate_report.py` exits non-zero after saving the report, and leaves the week unfinished in `status.json` so the retrigger workflow redoes it). The commit step still runs unless the run is cancelled, so the fetched metadata and any finished reports are pushed first. Claude runs print their token usage and an estimated cost, from the list prices in `CLAUDE_PRICES` in `llm_client.py`, and add the same line to the GitHub job summary.
