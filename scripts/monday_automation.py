"""Daily Monday.com triage automation, v2.

Runs every weekday morning via GitHub Actions. Two-model split:
  - claude-sonnet-4-6 drives the triage / selection / posting loop
  - claude-opus-4-7 is invoked only for content drafting via the
    `draft_content` tool

Boards are hardcoded. The summary lives as a single recurring item on the
Redline board; each run posts a new update on it. Drafts on user tasks are
posted as updates with a hidden marker so re-runs are idempotent.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import anthropic
import requests

# --------------------------------------------------------------------------- #
# Hardcoded constants — no schema discovery in v2.                            #
# --------------------------------------------------------------------------- #

# TODO: fill in the Monday user ID for David Knutson before enabling the
# scheduled workflow. Find it via the Monday UI or a one-off `me { id }` query.
USER_ID: int | None = None

BOARD_IDS: dict[str, int] = {
    "clear_choice": 18392222034,
    "johnston":     18392223824,
    "weidemann":    18392223880,
    "redline":      18392230308,
}
SUMMARY_BOARD_ID: int = 18392230308

MONDAY_API_URL = "https://api.monday.com/v2"
MONDAY_API_VERSION = "2024-10"

TRIAGE_MODEL = "claude-sonnet-4-6"
TRIAGE_MAX_TOKENS = 8_000

DRAFT_MODEL = "claude-opus-4-7"
DRAFT_MAX_TOKENS = 16_000

MAX_TURNS = 40
TASK_BUDGET_TOKENS = 400_000

STATE_PATH = Path(__file__).parent / ".automation_state.json"
SUMMARY_ITEM_NAME = "Daily Automation Log"
MARKER_PREFIX = "<!-- redline-automation:"
MARKER_TEMPLATE = MARKER_PREFIX + "{date} -->"

# --------------------------------------------------------------------------- #
# Write blocklist — same regex as v1.                                         #
# --------------------------------------------------------------------------- #

# Any GraphQL string containing one of these as an identifier is rejected
# before it can hit the API. The only writes the automation may perform are
# `create_update` (drafts on tasks + summary updates) and `create_item` (the
# one-time creation of the summary item itself).
FORBIDDEN_MUTATION_RE = re.compile(
    r"\b("
    r"delete_\w+"
    r"|archive_\w+"
    r"|change_\w+"
    r"|move_item_\w+"
    r"|duplicate_\w+"
    r"|clear_item_updates"
    r"|remove_users_from_\w+"
    r"|remove_teams_from_\w+"
    r"|deactivate_users"
    r")\b",
    re.IGNORECASE,
)

WRITE_OP_RE = re.compile(r"\b(create_update|create_item)\b", re.IGNORECASE)


def _verify_blocklist() -> None:
    """16-string verification: 13 should be blocked, 3 should pass through."""
    blocked = [
        "mutation { delete_item (item_id: 1) { id } }",
        "mutation { delete_board (board_id: 1) { id } }",
        "mutation { archive_item (item_id: 1) { id } }",
        "mutation { change_column_value (item_id: 1) { id } }",
        "mutation { change_simple_column_value (item_id: 1) { id } }",
        "mutation { change_multiple_column_values (item_id: 1) { id } }",
        "mutation { move_item_to_board (item_id: 1) { id } }",
        "mutation { move_item_to_group (item_id: 1) { id } }",
        "mutation { duplicate_item (item_id: 1) { id } }",
        "mutation { clear_item_updates (item_id: 1) { id } }",
        "mutation { remove_users_from_board (board_id: 1) { id } }",
        "mutation { remove_teams_from_board (board_id: 1) { id } }",
        "mutation { deactivate_users (user_ids: [1]) { id } }",
    ]
    allowed = [
        'mutation { create_update (item_id: 1, body: "x") { id } }',
        'mutation { create_item (board_id: 1, item_name: "x") { id } }',
        "query { boards (ids: [1]) { items_page { items { id } } } }",
    ]
    assert len(blocked) + len(allowed) == 16
    for q in blocked:
        if not FORBIDDEN_MUTATION_RE.search(q):
            raise AssertionError(f"blocklist failed to catch: {q!r}")
    for q in allowed:
        if FORBIDDEN_MUTATION_RE.search(q):
            raise AssertionError(f"blocklist incorrectly blocked: {q!r}")


# --------------------------------------------------------------------------- #
# Monday API transport.                                                       #
# --------------------------------------------------------------------------- #


def _monday_request(query: str, variables: dict | None, token: str) -> dict:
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


def monday_graphql(
    query: str,
    variables: dict | None,
    token: str,
    *,
    dry_run: bool,
) -> dict:
    match = FORBIDDEN_MUTATION_RE.search(query)
    if match:
        raise PermissionError(
            f"Refused: query contains forbidden destructive operation "
            f"'{match.group(0)}'. This automation only performs create_update "
            f"and create_item."
        )
    if dry_run and WRITE_OP_RE.search(query):
        op = WRITE_OP_RE.search(query).group(1).lower()
        print(
            f"[DRY_RUN] would call {op}\n"
            f"  query: {query}\n"
            f"  variables: {json.dumps(variables or {}, indent=2)}",
            flush=True,
        )
        return {"data": {op: {"id": f"DRY_RUN_{op}"}}}
    return _monday_request(query, variables, token)


# --------------------------------------------------------------------------- #
# State file.                                                                 #
# --------------------------------------------------------------------------- #


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text() or "{}")
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")


def ensure_summary_item(token: str, dry_run: bool) -> str:
    state = load_state()
    if state.get("summary_item_id"):
        return str(state["summary_item_id"])

    print(
        f"No summary item recorded; creating '{SUMMARY_ITEM_NAME}' on board "
        f"{SUMMARY_BOARD_ID}",
        flush=True,
    )
    query = (
        "mutation ($board_id: ID!, $item_name: String!) { "
        "create_item(board_id: $board_id, item_name: $item_name) { id } }"
    )
    variables = {"board_id": str(SUMMARY_BOARD_ID), "item_name": SUMMARY_ITEM_NAME}
    result = monday_graphql(query, variables, token, dry_run=dry_run)
    if dry_run:
        return "DRY_RUN_create_item"
    if result.get("errors"):
        raise RuntimeError(f"Failed to create summary item: {result['errors']}")
    item_id = str(result["data"]["create_item"]["id"])
    state["summary_item_id"] = item_id
    save_state(state)
    return item_id


# --------------------------------------------------------------------------- #
# Token budget.                                                               #
# --------------------------------------------------------------------------- #


class BudgetExceeded(RuntimeError):
    pass


class TokenBudget:
    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.totals = {"input": 0, "output": 0, "cache_read": 0, "cache_create": 0}

    def add(self, usage: object) -> None:
        self.totals["input"] += getattr(usage, "input_tokens", 0) or 0
        self.totals["output"] += getattr(usage, "output_tokens", 0) or 0
        self.totals["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.totals["cache_create"] += getattr(usage, "cache_creation_input_tokens", 0) or 0

    @property
    def total(self) -> int:
        return sum(self.totals.values())

    def assert_within(self) -> None:
        if self.total > self.cap:
            raise BudgetExceeded(
                f"TASK_BUDGET_TOKENS exceeded: {self.total} > {self.cap}. "
                f"Breakdown: {self.totals}"
            )


# --------------------------------------------------------------------------- #
# System prompts.                                                             #
# --------------------------------------------------------------------------- #


TRIAGE_SYSTEM_TEMPLATE = """You are an automated weekday morning assistant for David Knutson, a solo operator. Your job is to draft work for tasks he owns so he can review on his next pass through Monday.com.

Run context
===========
- Today (UTC): {today}
- Monday API version: {api_version}
- Monday user ID for David: {user_id}
- Boards in scope (only these four — do not touch anything else):
{board_lines}
- Summary item ID (post the daily summary as an update on this item): {summary_item_id}
- DRY_RUN mode: {dry_run}

Loop
====
For each board in scope:
  1. Use `monday_graphql` to list active items AND subitems on the board.
  2. Filter to those that are BOTH:
       a) assigned to user ID {user_id} (a Person/People column whose value contains that ID), OR have no Person column (David is solo — uncolumned items count as his); AND
       b) due today or overdue per a Date column (date <= {today}).
  3. For each surviving task, fetch its updates. If any update body contains the marker `{marker_prefix}{today} -->` then this run already drafted on it — log "ALREADY DRAFTED <task_name>" and skip.
  4. Otherwise classify:
     - CONTENT: deliverable is publish-ready copy (blog, email, social, ad, newsletter, landing page, etc.). Call the `draft_content` tool with full context to get the body from the high-quality drafting model. Then post it via `create_update`.
     - SUGGESTED FILL: required columns are empty / unclear. Draft inline a checklist of the values you'd put in each empty field with one-line reasoning. DO NOT change column values — only post as an update.
     - FLAGGED STALE: past due, no recent activity, no clear next action. Inline summarize what's there and propose 1-3 concrete next steps.
     - AMBIGUOUS: treat as FLAGGED STALE.
  5. Every `create_update` body you post on a task MUST end with this exact marker on its own line so the next run can detect it:
       {marker_template}
     (Replace YYYY-MM-DD with today: {today}.)
  6. If a task fails, log the error and continue to the next.

After all four boards
=====================
Post a single `create_update` on the summary item (id: {summary_item_id}) listing every action you took today. Group by board. For each action note: task name, action (DRAFTED CONTENT / SUGGESTED FILL / FLAGGED STALE / SKIPPED / ALREADY DRAFTED / ERROR), one-sentence summary. Mention the count at the top. Append the marker line at the bottom.

Hard rules
==========
- The ONLY writes you may perform are `create_update` and `create_item`. Everything else is forbidden — the transport layer rejects `delete_*`, `archive_*`, `change_*`, `move_item_*`, `duplicate_*`, `clear_item_updates`, `remove_users_from_*`, `remove_teams_from_*`, `deactivate_users`.
- Do NOT call `create_item`. The summary item already exists at id {summary_item_id}; you only post updates on it.
- Never auto-publish content anywhere. Updates ARE the deliverable — David reads them and decides whether to ship.
- Do NOT mutate column values, even via the `change_*` family. If something needs to change, describe it in the update.
- Stay in the four boards above. Do not touch any other board.
- For paginated reads use `items_page` with `cursor` and `limit`. Request only the columns you need.

Tool usage
==========
- `monday_graphql(query, variables)` — for reads and the two allowed writes
- `draft_content(...)` — call BEFORE `create_update` for CONTENT tasks. Returns the drafted body. Append the marker line then post via `create_update`. Do not call `draft_content` for SUGGESTED FILL or FLAGGED STALE — those are short and you write them inline yourself.

Begin when you receive the user's first message.
"""


DRAFT_SYSTEM = """You are a senior copywriter producing publish-ready content for David Knutson, a solo operator who runs four small business / agency boards. The user message contains everything you need: task name, board context, channel, audience, brief, and any sub-deliverables.

Output requirements
- Return ONLY the finished content body, no preamble, no meta-commentary, no labels like "Here is the draft".
- Match best practice for the channel (length, structure, tone, formatting).
- Be concrete, on-brand, and factual. If the brief is thin, make tasteful inferences and proceed — do NOT ask questions.
- If the task has sub-deliverables, address each one in the appropriate place.
- If multiple variants are appropriate for the channel (e.g. several social captions, A/B subject lines), produce them clearly delimited.
- Do NOT include the automation marker — the caller appends it.
"""


def build_triage_system(now: datetime, summary_item_id: str, dry_run: bool) -> list[dict]:
    today = now.strftime("%Y-%m-%d")
    board_lines = "\n".join(
        f"    - {name}: {bid}" for name, bid in BOARD_IDS.items()
    )
    text = TRIAGE_SYSTEM_TEMPLATE.format(
        today=today,
        api_version=MONDAY_API_VERSION,
        user_id=USER_ID,
        board_lines=board_lines,
        summary_item_id=summary_item_id,
        dry_run="ON — every create_update / create_item will be logged but not sent" if dry_run else "OFF",
        marker_prefix=MARKER_PREFIX,
        marker_template=MARKER_TEMPLATE.format(date=today),
    )
    return [{
        "type": "text",
        "text": text,
        "cache_control": {"type": "ephemeral"},
    }]


# --------------------------------------------------------------------------- #
# Tools exposed to the triage model.                                          #
# --------------------------------------------------------------------------- #


TRIAGE_TOOLS = [
    {
        "name": "monday_graphql",
        "description": (
            "Execute a GraphQL query or mutation against the Monday.com v2 API. "
            "Use this for everything Monday-related: listing items, querying "
            "columns, reading updates, posting drafts via create_update. The "
            "transport layer enforces the write blocklist; only create_update "
            "and create_item are allowed as writes. Returns the raw JSON "
            "response (which may include `data` and/or `errors`)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "variables": {"type": "object", "additionalProperties": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "draft_content",
        "description": (
            "Generate publish-ready content for a CONTENT-type task using the "
            "high-quality drafting model. Returns the drafted body as a "
            "string. Use ONLY for tasks whose deliverable is actual copy "
            "(blog, email, social, ad, newsletter, landing page, etc.). Do "
            "NOT use for SUGGESTED FILL or FLAGGED STALE — write those "
            "inline yourself."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_name": {"type": "string"},
                "board_name": {"type": "string"},
                "channel": {
                    "type": "string",
                    "description": "e.g. 'blog post', 'instagram caption', 'cold email subject + body', 'landing page hero'",
                },
                "audience": {"type": "string"},
                "brief": {
                    "type": "string",
                    "description": "Everything you know from item context: column values, prior updates, related items, constraints.",
                },
                "sub_items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Sub-deliverables to address, if any.",
                },
            },
            "required": ["task_name", "board_name", "channel", "audience", "brief"],
        },
    },
]


# --------------------------------------------------------------------------- #
# Drafting (Opus) sub-call.                                                   #
# --------------------------------------------------------------------------- #


def run_draft(
    client: anthropic.Anthropic,
    tool_input: dict,
    budget: TokenBudget,
) -> str:
    user_text_parts = [
        f"Task: {tool_input['task_name']}",
        f"Board: {tool_input['board_name']}",
        f"Channel: {tool_input['channel']}",
        f"Audience: {tool_input['audience']}",
        "",
        "Brief:",
        tool_input["brief"],
    ]
    sub_items = tool_input.get("sub_items") or []
    if sub_items:
        user_text_parts += ["", "Sub-deliverables:"]
        user_text_parts += [f"- {s}" for s in sub_items]

    with client.messages.stream(
        model=DRAFT_MODEL,
        max_tokens=DRAFT_MAX_TOKENS,
        system=DRAFT_SYSTEM,
        messages=[{"role": "user", "content": "\n".join(user_text_parts)}],
        thinking={"type": "adaptive"},
        output_config={"effort": "xhigh"},
    ) as stream:
        response = stream.get_final_message()

    budget.add(response.usage)
    budget.assert_within()
    return "".join(b.text for b in response.content if b.type == "text").strip()


# --------------------------------------------------------------------------- #
# Main loop (Sonnet).                                                         #
# --------------------------------------------------------------------------- #


def main() -> int:
    _verify_blocklist()

    if USER_ID is None:
        print(
            "ERROR: USER_ID is not set. Edit scripts/monday_automation.py and "
            "fill in the Monday user ID for David Knutson before running.",
            file=sys.stderr,
        )
        return 2

    monday_token = os.environ["MONDAY_API_TOKEN"]
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes", "on"}

    client = anthropic.Anthropic()
    now = datetime.now(timezone.utc)
    print(
        f"=== Monday.com daily run @ {now.isoformat()} "
        f"(DRY_RUN={'ON' if dry_run else 'OFF'}) ===",
        flush=True,
    )

    summary_item_id = ensure_summary_item(monday_token, dry_run)
    print(f"Summary item: {summary_item_id}", flush=True)

    system = build_triage_system(now, summary_item_id, dry_run)
    messages: list[dict] = [{
        "role": "user",
        "content": (
            f"Begin the daily run for {now.strftime('%Y-%m-%d')}. Process the "
            f"four hardcoded boards in order, then post the summary update on "
            f"item {summary_item_id}."
        ),
    }]

    budget = TokenBudget(TASK_BUDGET_TOKENS)

    try:
        for turn in range(MAX_TURNS):
            with client.messages.stream(
                model=TRIAGE_MODEL,
                max_tokens=TRIAGE_MAX_TOKENS,
                system=system,
                tools=TRIAGE_TOOLS,
                messages=messages,
                output_config={"effort": "standard"},
            ) as stream:
                response = stream.get_final_message()

            budget.add(response.usage)
            budget.assert_within()

            for block in response.content:
                if block.type == "text" and block.text.strip():
                    print(f"\n[turn {turn} text]\n{block.text}", flush=True)

            if response.stop_reason == "end_turn":
                print("\n=== Run complete ===", flush=True)
                break
            if response.stop_reason != "tool_use":
                print(
                    f"\n[turn {turn}] Unexpected stop_reason: {response.stop_reason}",
                    file=sys.stderr,
                )
                break

            messages.append({"role": "assistant", "content": response.content})

            tool_results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                try:
                    if block.name == "monday_graphql":
                        result = monday_graphql(
                            block.input["query"],
                            block.input.get("variables"),
                            monday_token,
                            dry_run=dry_run,
                        )
                        content = json.dumps(result)
                        if len(content) > 80_000:
                            content = content[:80_000] + "\n...[truncated]"
                        is_error = bool(result.get("errors"))
                    elif block.name == "draft_content":
                        content = run_draft(client, block.input, budget)
                        is_error = False
                    else:
                        content = f"Unknown tool: {block.name}"
                        is_error = True
                except BudgetExceeded:
                    raise
                except Exception as e:
                    content = f"ERROR: {type(e).__name__}: {e}"
                    is_error = True
                preview = content[:400] + ("..." if len(content) > 400 else "")
                print(f"[turn {turn} tool {block.name}] {preview}", flush=True)
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": content,
                    "is_error": is_error,
                })

            messages.append({"role": "user", "content": tool_results})
        else:
            print(
                f"Hit MAX_TURNS={MAX_TURNS} without natural end_turn",
                file=sys.stderr,
            )
    except BudgetExceeded as e:
        print(f"\nABORT: {e}", file=sys.stderr)
        print(f"\n=== Token usage ===\n{json.dumps(budget.totals, indent=2)}", flush=True)
        return 3

    print(
        "\n=== Token usage ===\n"
        f"  input:        {budget.totals['input']}\n"
        f"  output:       {budget.totals['output']}\n"
        f"  cache_read:   {budget.totals['cache_read']}\n"
        f"  cache_create: {budget.totals['cache_create']}\n"
        f"  total:        {budget.total} / {budget.cap}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
