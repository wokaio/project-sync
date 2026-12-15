#!/usr/bin/env python3
"""Two-way sync between a GitHub Project's Status field and issue status.

People drag cards on the board; agents set the issue's repository status.
Neither change records a usable timestamp (issue status has none), so each
run compares the current statuses with the snapshot from the previous run
to tell which side moved, and copies that side to the other:

  board moved, issue did not  -> set issue status
  issue moved, board did not  -> set board Status
  both moved to different stages -> the side updated last wins

Only a status change counts as a move, so a comment that bumps the issue's
updatedAt is ignored. updatedAt only breaks the tie when both statuses moved
since the last pass.

Statuses are compared by stage, so equivalent values never overwrite each
other (board "Testing" and issue "In review" already agree). An item seen
for the first time is only recorded, never written.

Env:
  GH_TOKEN       token that can read/write the org's projects and issues
  ORG            organization login (default: wokaio)
  PROJECTS       space-separated project numbers
  SNAPSHOT       snapshot file path (default: state/snapshot.json)
  DRY_RUN        "true" logs planned changes without writing (default: true)
  ITERATIONS     passes per run (default: 1)
  INTERVAL       seconds between passes (default: 60)
  VERBOSE        "true" logs each item; keep off where logs are public, since
                 private repository names and statuses would show
"""
import json
import os
import sys
import time
import urllib.request

ORG = os.environ.get("ORG", "wokaio")
PROJECTS = [int(p) for p in os.environ["PROJECTS"].split()]
SNAPSHOT = os.environ.get("SNAPSHOT", "state/snapshot.json")
DRY_RUN = os.environ.get("DRY_RUN", "true") == "true"
ITERATIONS = int(os.environ.get("ITERATIONS", "1"))
INTERVAL = int(os.environ.get("INTERVAL", "60"))
VERBOSE = os.environ.get("VERBOSE", "false") == "true"

BOARD_STAGE = {"To Do": "todo", "In Progress": "doing", "Resolved": "review",
               "Testing": "review", "Done": "done"}
ISSUE_STAGE = {"Draft": "todo", "Backlog": "todo", "Todo": "todo",
               "In progress": "doing", "In review": "review", "Done": "done",
               "Not planned": "done", "Duplicate": "done"}
BOARD_FOR_STAGE = {"todo": "To Do", "doing": "In Progress",
                   "review": "Resolved", "done": "Done"}
ISSUE_FOR_STAGE = {"todo": "Todo", "doing": "In progress",
                   "review": "In review", "done": "Done"}

ITEMS_QUERY = """
query($org: String!, $number: Int!, $after: String) {
  organization(login: $org) {
    projectV2(number: $number) {
      id
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          content {
            ... on Issue {
              id number updatedAt status { name }
              repository { nameWithOwner planningStatuses(first: 20) { nodes { id name } } }
            }
          }
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name updatedAt }
          }
        }
      }
    }
  }
}"""

SET_BOARD = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item,
    fieldId: $field, value: {singleSelectOptionId: $option}}) { projectV2Item { id } }
}"""

SET_ISSUE = """
mutation($issue: ID!, $status: ID!) {
  setIssueStatus(input: {issueId: $issue, statusId: $status}) { issue { id } }
}"""


def graphql(query, **variables):
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        body = json.load(response)
    if body.get("errors"):
        raise RuntimeError(body["errors"][0].get("message", "GraphQL error"))
    return body["data"]


def load_project(number):
    """Return (project, items); items are issues that have a repository status."""
    after, items, project = None, [], None
    while True:
        data = graphql(ITEMS_QUERY, org=ORG, number=number, after=after)
        project = data["organization"]["projectV2"]
        page = project["items"]
        for node in page["nodes"]:
            issue = node["content"] or {}
            value = node["fieldValueByName"] or {}
            board = value.get("name")
            status = (issue.get("status") or {}).get("name")
            if not issue.get("id") or status is None:
                continue
            items.append({
                "item": node["id"],
                "issue": issue["id"],
                "ref": f'{issue["repository"]["nameWithOwner"]}#{issue["number"]}',
                "board": board,
                "status": status,
                "board_updated": value.get("updatedAt") or "",
                "issue_updated": issue.get("updatedAt") or "",
                "issue_statuses": {s["name"]: s["id"] for s in
                                   issue["repository"]["planningStatuses"]["nodes"]},
            })
        if not page["pageInfo"]["hasNextPage"]:
            return project, items
        after = page["pageInfo"]["endCursor"]


def decide(item, previous):
    """Return ("issue"|"board", target name) or None."""
    board_stage = BOARD_STAGE.get(item["board"])
    issue_stage = ISSUE_STAGE.get(item["status"])
    if board_stage is None or issue_stage is None or board_stage == issue_stage:
        return None
    if previous is None:
        return None  # first sight: no way to tell which side is newer
    board_moved = board_stage != previous["board"]
    issue_moved = issue_stage != previous["issue"]
    if board_moved and issue_moved:
        board_moved = item.get("board_updated", "") >= item.get("issue_updated", "")
    if board_moved:
        return "issue", ISSUE_FOR_STAGE[board_stage]
    if issue_moved:
        return "board", BOARD_FOR_STAGE[issue_stage]
    return None  # disagreement predates the snapshot; leave it to people


def sync_pass(snapshot):
    totals = {"issue": 0, "board": 0}
    seen = set()
    for number in PROJECTS:
        project, items = load_project(number)
        options = {o["name"]: o["id"] for o in project["field"]["options"]}
        counts = {"issue": 0, "board": 0}
        for item in items:
            seen.add(item["item"])
            change = decide(item, snapshot.get(item["item"]))
            if change and change[0] == "issue" and change[1] not in item["issue_statuses"]:
                print(f"  warning: a repository has no issue status {change[1]!r}")
                change = None
            if change and change[0] == "board" and change[1] not in options:
                print(f"  warning: project {number} has no Status {change[1]!r}")
                change = None
            if change:
                side, target = change
                counts[side] += 1
                if VERBOSE:
                    print(f'  {item["ref"]}: board {item["board"]!r}, issue '
                          f'{item["status"]!r} -> {side} {target!r}')
                if not DRY_RUN:
                    if side == "issue":
                        graphql(SET_ISSUE, issue=item["issue"],
                                status=item["issue_statuses"][target])
                        item["status"] = target
                    else:
                        graphql(SET_BOARD, project=project["id"], item=item["item"],
                                field=project["field"]["id"], option=options[target])
                        item["board"] = target
            snapshot[item["item"]] = {"board": BOARD_STAGE.get(item["board"]),
                                      "issue": ISSUE_STAGE.get(item["status"])}
        print(f"project {number}: {counts['issue']} issue(s), {counts['board']} board item(s)")
        for side in totals:
            totals[side] += counts[side]
    for key in set(snapshot) - seen:
        del snapshot[key]  # item left the projects or lost its issue status
    verb = "would change" if DRY_RUN else "changed"
    print(f"{verb}: {totals['issue']} issue(s), {totals['board']} board item(s)")


def main():
    try:
        with open(SNAPSHOT) as f:
            snapshot = json.load(f)
    except FileNotFoundError:
        snapshot = {}
    print(f"dry run: {DRY_RUN}, snapshot entries: {len(snapshot)}")
    for i in range(ITERATIONS):
        if i:
            time.sleep(INTERVAL)
        sync_pass(snapshot)
        os.makedirs(os.path.dirname(SNAPSHOT) or ".", exist_ok=True)
        with open(SNAPSHOT, "w") as f:
            json.dump(snapshot, f)


if __name__ == "__main__":
    sys.exit(main())
