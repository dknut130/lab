# Monday automation: migrating v1 → v2

v2 lives on branch `claude/monday-automation-v2`. v1 (`claude/automate-monday-tasks-b5kOj`) is kept untouched.

## What changed

- Hardcoded `USER_ID`, `BOARD_IDS`, `SUMMARY_BOARD_ID` — no schema discovery.
- Two-model split: `claude-sonnet-4-6` runs the triage loop; `claude-opus-4-7` is invoked via the `draft_content` tool only for CONTENT-type tasks.
- `task-budgets-2026-03-13` beta dropped. Hard `TASK_BUDGET_TOKENS = 400_000` cap enforced in-script (run aborts and exits 3 if exceeded).
- Idempotency: every automation update ends with `<!-- redline-automation:YYYY-MM-DD -->`. Before drafting, the model queries existing updates and skips tasks already drafted today.
- `DRY_RUN` env var (default `false`). When on, every `create_update` / `create_item` is logged but not sent.
- Daily summary is now a single recurring item (`Daily Automation Log`) on the Redline board. Its ID is stored in `scripts/.automation_state.json` and committed back by the workflow with `[skip ci]`. Each subsequent run posts a new update on that one item.
- `MAX_TURNS` lowered from 80 → 40.

## Cutover steps

1. **Disable the v1 workflow.** In GitHub → Actions → "Daily Monday.com Automation" (the v1 workflow on `claude/automate-monday-tasks-b5kOj`), use the `…` menu → "Disable workflow". Or merge a commit on that branch removing its `on:` triggers.
2. **Fill in `USER_ID`** in `scripts/monday_automation.py` (search for the `TODO`). The script exits with code 2 until this is set. Easiest way: hit the Monday API once with `query { me { id } }` using the same token.
3. **Confirm secrets** `ANTHROPIC_API_KEY` and `MONDAY_API_TOKEN` exist on the repo.
4. **Smoke test with DRY_RUN.** Actions → "Daily Monday.com Automation (v2)" → "Run workflow" → set `dry_run = true`. Read the logs: every `create_update` / `create_item` should appear as a `[DRY_RUN] would call …` line, no real writes should happen, and no commit should be pushed (state file is only written on real first run).
5. **First real run.** Re-run "Run workflow" with `dry_run = false`. The workflow will:
   - create the `Daily Automation Log` item on the Redline board,
   - write `scripts/.automation_state.json`,
   - commit it with `[skip ci]` and push.
   Verify the item exists and the state file commit landed on `claude/monday-automation-v2`.
6. **Let the schedule take over.** Cron stays at `0 9 * * 1-5`. Subsequent runs reuse the stored summary item ID and post one new update on it per day.

## Rollback

If v2 misbehaves, disable its workflow, re-enable v1's, and revert the state-file commits if you want a clean slate. v1 files are intact on `claude/automate-monday-tasks-b5kOj`.
