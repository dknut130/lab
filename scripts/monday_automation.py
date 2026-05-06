"""Daily Monday.com triage automation.

Runs every weekday morning via GitHub Actions. Uses Claude Opus 4.7 with one
Monday GraphQL tool to scan boards, act on tasks assigned to David Knutson
that are due today or overdue, and post a summary to the Redline Digital board.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

import anthropic
import requests

MONDAY_API_URL = "https://api.monday.com/v2"
MONDAY_API_VERSION = "2024-10"
USER_NAME = "David Knutson"
EXCLUDED_BOARDS = ["Expenses"]
SUMMARY_BOARD_NAME = "Redline Digital"

MODEL = "claude-opus-4-7"
MAX_TURNS = 80
MAX_TOKENS_PER_TURN = 32000
TASK_BUDGET_TOKENS = 1_500_000


def monday_graphql(query: str, variables: dict | None, token: str) -> dict:
    resp = requests.post(
        MONDAY_API_URL,
        headers={
            "Authorization": token,
            "API-Version": MONDAY_API_VERSION,
            "Content-Type": "application/json",
        },
        json={"query": query, "variables": variables or {}},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()


SYSTEM_TEMPLATE = """You are an automated assistant that runs every weekday morning to triage and act on Monday.com tasks for {user_name}.

Your job
========
1. Resolve the Monday user ID for "{user_name}" (use the `users` GraphQL query).
2. List every active board in the account, EXCLUDING any board whose name (case-insensitive) is in: {excluded_boards}.
3. For each non-excluded board, find every item that is BOTH:
   a) Assigned to {user_name} (a Person/People column whose value contains his user ID), AND
   b) Due today or overdue (a Date column whose date is on or before today, UTC).
4. For each such item, decide what to do based on board context, item context (column values, recent updates, group), and the item's name:
   - CONTENT TASK (write copy, draft a post, blog, email, social, ad, newsletter, etc.):
       Write the requested content using best practices for the channel and audience. Be on-brand, factual, and concise.
       Post the content as an UPDATE on the item via `create_update`.
   - MISSING INFORMATION (empty required columns, unclear status, blank description):
       Infer reasonable values from item name, board context, and other items in the same group/board.
       Fill them in via `change_simple_column_value` or `change_column_value`.
       Then post a brief update summarizing what you filled in and why.
   - STALE (past due, no recent updates, no clear next action, or otherwise stuck):
       Post an update flagging it stale and propose a concrete next step.
   - If the item type is genuinely ambiguous, treat it as STALE.
5. When every relevant item is processed, post a summary on the "{summary_board}" board:
   a) Find the board ID for "{summary_board}".
   b) Create a new item there named exactly: "Daily Automation Summary - {today}".
   c) Post one update on that new item listing every action you took today. For each action: board name, item name, action taken (CONTENT / FILLED / STALE / SKIPPED), and a one-sentence reason. Group by board.
6. Output a final plain-text run summary for the workflow log.

Rules
=====
- Use the `monday_graphql` tool for EVERYTHING. The Monday API version is {api_version}.
- Be deliberate: read item context (column values, recent updates) before acting.
- Discover column IDs and types per board — they are NOT consistent across boards. Inspect `columns {{ id title type settings_str }}` first.
- For mutations, use:
  - `create_update(item_id: ID!, body: String!)` for updates
  - `change_simple_column_value(board_id: ID!, item_id: ID!, column_id: String!, value: String!)` for plain values
  - `change_column_value(board_id: ID!, item_id: ID!, column_id: String!, value: JSON!)` for structured values (status, person, date, etc.) — `value` must be a JSON-encoded string
  - `create_item(board_id: ID!, item_name: String!, group_id: String, column_values: JSON)` to create new items
- For paginated reads use `items_page` with `cursor` and `limit`. Request only the columns you need.
- If one item fails (e.g., a mutation returns errors), record the error, optionally post an update on that item describing the issue, and continue. Never abort the whole run for a single failure.
- Do NOT act on items that aren't assigned to {user_name} or aren't due/overdue.
- Do NOT act on items in any board listed in {excluded_boards}.
- Keep updates professional, on-brand, and concise — teammates will read them.
- When in doubt about a content task's channel or audience, infer from board name and surrounding items, then default to a professional, factual tone.
- Begin when you receive the user's first message.
"""


def build_system(now: datetime) -> list[dict]:
    text = SYSTEM_TEMPLATE.format(
        user_name=USER_NAME,
        excluded_boards=EXCLUDED_BOARDS,
        summary_board=SUMMARY_BOARD_NAME,
        today=now.strftime("%Y-%m-%d"),
        api_version=MONDAY_API_VERSION,
    )
    return [{
        "type": "text",
        "text": text,
        "cache_control": {"type": "ephemeral"},
    }]


TOOLS = [{
    "name": "monday_graphql",
    "description": (
        "Execute a GraphQL query or mutation against the Monday.com v2 API. "
        "Use this for everything: listing boards, querying items and columns, "
        "posting updates, changing column values, creating items. Returns the "
        "raw JSON response from the API (which may contain `data` and/or `errors`)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The GraphQL query or mutation string.",
            },
            "variables": {
                "type": "object",
                "description": "Optional variables for the GraphQL operation.",
                "additionalProperties": True,
            },
        },
        "required": ["query"],
    },
}]


def main() -> int:
    monday_token = os.environ["MONDAY_API_TOKEN"]
    client = anthropic.Anthropic()
    now = datetime.now(timezone.utc)
    print(f"=== Monday.com daily run @ {now.isoformat()} ===", flush=True)

    system = build_system(now)
    messages: list[dict] = [{
        "role": "user",
        "content": f"Begin the daily run for {now.strftime('%Y-%m-%d')}. Process every relevant item, then post the summary on the {SUMMARY_BOARD_NAME} board.",
    }]

    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_create": 0}

    for turn in range(MAX_TURNS):
        with client.messages.stream(
            extra_headers={"anthropic-beta": "task-budgets-2026-03-13"},
            model=MODEL,
            max_tokens=MAX_TOKENS_PER_TURN,
            system=system,
            tools=TOOLS,
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={
                "effort": "xhigh",
                "task_budget": {"type": "tokens", "total": TASK_BUDGET_TOKENS},
            },
        ) as stream:
            response = stream.get_final_message()

        usage = response.usage
        totals["input"] += getattr(usage, "input_tokens", 0) or 0
        totals["output"] += getattr(usage, "output_tokens", 0) or 0
        totals["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
        totals["cache_create"] += getattr(usage, "cache_creation_input_tokens", 0) or 0

        for block in response.content:
            if block.type == "text" and block.text.strip():
                print(f"\n[turn {turn} text]\n{block.text}", flush=True)

        if response.stop_reason == "end_turn":
            print("\n=== Run complete ===", flush=True)
            break

        if response.stop_reason != "tool_use":
            print(f"\n[turn {turn}] Unexpected stop_reason: {response.stop_reason}", file=sys.stderr)
            break

        messages.append({"role": "assistant", "content": response.content})

        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            if block.name != "monday_graphql":
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": f"Unknown tool: {block.name}",
                    "is_error": True,
                })
                continue
            try:
                result = monday_graphql(
                    block.input["query"],
                    block.input.get("variables"),
                    monday_token,
                )
                content = json.dumps(result)
                if len(content) > 80_000:
                    content = content[:80_000] + "\n...[truncated]"
                is_error = bool(result.get("errors"))
            except Exception as e:
                content = f"ERROR: {type(e).__name__}: {e}"
                is_error = True
            print(f"[turn {turn} tool] {content[:400]}{'...' if len(content) > 400 else ''}", flush=True)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": content,
                "is_error": is_error,
            })

        messages.append({"role": "user", "content": tool_results})
    else:
        print(f"Hit MAX_TURNS={MAX_TURNS} without natural end_turn", file=sys.stderr)

    print(
        "\n=== Token usage ===\n"
        f"  input:        {totals['input']}\n"
        f"  output:       {totals['output']}\n"
        f"  cache_read:   {totals['cache_read']}\n"
        f"  cache_create: {totals['cache_create']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
