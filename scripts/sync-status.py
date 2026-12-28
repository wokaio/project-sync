#!/usr/bin/env python3
"""Add new issues/PRs to projects, and sync project Status with issue status.

Adding: each pass finds issues (and, if enabled, pull requests) created in
the org since the last pass and adds them to every project their repository
is linked to (a repository's Projects tab -> Link a project). A new issue
that already has a status gets the matching board Status, and a pull request
already merged or closed gets Done, but only while the card is empty or on
the default "To Do", so a card someone already moved is left alone. A new
card that is not done and has no sprint goes into the sprint running today.
Items removed from a board are not re-added, since only newly created ones
are considered.

Linking: when LINK_RULES is set, each run links repositories whose name
matches a rule to that rule's project, so naming a new repository correctly is
enough for its issues to reach the right board. A rule is an exact name, or a
prefix when it ends with "*". Links are only ever added; a repository already
linked anywhere is left alone. If the token may not link, new issues of those
repositories still go to the rule's project. Unlinked repositories that start like
LINK_WARN_PREFIX but match no rule are skipped and counted in the log.

Sprints: on the first pass of each week (Monday, Vietnam time), every open
project whose items changed during the past week gets the week's sprint if
it has none yet ("Sprint N" -> "Sprint N+1", same length), and items of the
sprint that just ended whose Status is not Done move to it. Done items stay
in their sprint; items without a sprint are left alone. A project with no
activity that week, or that never had a sprint, is skipped. Existing sprints
keep their IDs, so no item loses its value.

Syncing:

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
  LINK_RULES     space-separated name=project number, exact unless the name
                 ends with "*", e.g. "fado_erp=10 fado_erp_woka_*=10"
                 (default: empty, link nothing)
  LINK_WARN_PREFIX  report how many unlinked repositories start with this but
                 match no rule ("-" and "_" count as the same; default: none)
  SNAPSHOT       snapshot file path (default: state/snapshot.json)
  ADDED          auto-add state file path (default: state/added.json)
  SPRINTS        sprint state file path (default: state/sprints.json)
  TODAY          override today's date (YYYY-MM-DD) to test the sprint step
  ADD_PULL_REQUESTS  "true" also adds new pull requests (default: false; the
                 boards track issues, and PRs show through their linked issue)
  DRY_RUN        "true" logs planned changes without writing (default: true)
  ITERATIONS     passes per run (default: 1)
  INTERVAL       seconds between passes (default: 60)
  VERBOSE        "true" logs each item; keep off where logs are public, since
                 private repository names and statuses would show
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone

ORG = os.environ.get("ORG", "wokaio")
PROJECTS = [int(p) for p in os.environ["PROJECTS"].split()]
LINK_RULES = [(name.lower(), int(number)) for name, _, number in
              (rule.rpartition("=") for rule in os.environ.get("LINK_RULES", "").split())]
LINK_WARN_PREFIX = os.environ.get("LINK_WARN_PREFIX", "").lower().replace("-", "_")
SNAPSHOT = os.environ.get("SNAPSHOT", "state/snapshot.json")
ADDED = os.environ.get("ADDED", "state/added.json")
SPRINTS = os.environ.get("SPRINTS", "state/sprints.json")
TODAY = os.environ.get("TODAY")
SPRINT_TZ = timezone(timedelta(hours=7))  # weeks start Monday 00:00 in Vietnam
ADD_PULL_REQUESTS = os.environ.get("ADD_PULL_REQUESTS", "false") == "true"
# Look back this far on every pass, skipping items already handled, so an
# item created while a run was starting or failing is still picked up.
ADD_OVERLAP_SECONDS = 1800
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


LINKED_QUERY = """
query($org: String!) {
  organization(login: $org) {
    projectsV2(first: 50) {
      nodes {
        id number closed
        field(name: "Status") {
          ... on ProjectV2SingleSelectField { id options { id name } }
        }
        fields(first: 50) {
          nodes {
            ... on ProjectV2IterationField {
              id name
              configuration { iterations { id startDate duration } }
            }
          }
        }
        repositories(first: 100) { nodes { nameWithOwner } }
      }
    }
  }
}"""

REPOSITORIES_QUERY = """
query($org: String!, $after: String) {
  organization(login: $org) {
    repositories(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id name nameWithOwner isArchived projectsV2(first: 1) { totalCount } }
    }
  }
}"""

LINK_REPOSITORY = """
mutation($project: ID!, $repository: ID!) {
  linkProjectV2ToRepository(input: {projectId: $project, repositoryId: $repository}) {
    repository { id }
  }
}"""

# Read each linked repository directly: search does not return private
# repositories' issues for the fine-grained token the workflow uses.
NEW_CONTENT_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    issues(first: 30, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { id createdAt status { name } }
    }
    pullRequests(first: 30, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes { id createdAt state }
    }
  }
}"""

ADD_ITEM = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
    item {
      id
      fieldValueByName(name: "Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
    }
  }
}"""


SPRINT_PROJECTS_QUERY = """
query($org: String!) {
  organization(login: $org) {
    projectsV2(first: 50) {
      nodes {
        id number closed
        fields(first: 50) {
          nodes {
          ... on ProjectV2IterationField {
            id name
            configuration {
              duration
              iterations { id title startDate duration }
              completedIterations { id title startDate duration }
            }
          }
          }
        }
      }
    }
  }
}"""

SPRINT_ITEMS_QUERY = """
query($project: ID!, $after: String) {
  node(id: $project) {
    ... on ProjectV2 {
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id updatedAt isArchived
          content {
            ... on Issue { updatedAt }
            ... on PullRequest { updatedAt }
            ... on DraftIssue { updatedAt }
          }
          sprint: fieldValueByName(name: "Sprint") {
            ... on ProjectV2ItemFieldIterationValue { iterationId }
          }
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}"""

SET_SPRINTS = """
mutation($field: ID!, $start: Date!, $duration: Int!, $iterations: [ProjectV2Iteration!]!) {
  updateProjectV2Field(input: {fieldId: $field, iterationConfiguration: {
      startDate: $start, duration: $duration, iterations: $iterations}}) {
    projectV2Field {
      ... on ProjectV2IterationField {
        configuration { iterations { id startDate } }
      }
    }
  }
}"""

SET_ITEM_SPRINT = """
mutation($project: ID!, $item: ID!, $field: ID!, $iteration: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item,
      fieldId: $field, value: {iterationId: $iteration}}) {
    clientMutationId
  }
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


# Repository -> project number, for unlinked repositories that match a rule.
MATCHED = {}


def link_target(name):
    """Project number for a repository name: exact rule first, then longest prefix."""
    name, best = name.lower(), None
    for pattern, number in LINK_RULES:
        if pattern == name:
            return number
        if pattern.endswith("*") and name.startswith(pattern[:-1]):
            if best is None or len(pattern) > best[0]:
                best = (len(pattern), number)
    return best and best[1]


def link_pass():
    """Link repositories to projects by name, following LINK_RULES."""
    if not LINK_RULES:
        return
    projects = {p["number"]: p for p in
                graphql(LINKED_QUERY, org=ORG)["organization"]["projectsV2"]["nodes"]}
    MATCHED.clear()
    after, linked, refused, unmatched = None, 0, 0, 0
    while True:
        page = graphql(REPOSITORIES_QUERY, org=ORG, after=after)["organization"]["repositories"]
        for repo in page["nodes"]:
            if repo["isArchived"] or repo["projectsV2"]["totalCount"]:
                continue
            number = link_target(repo["name"])
            if number is None:
                name = repo["name"].lower().replace("-", "_")
                if LINK_WARN_PREFIX and name.startswith(LINK_WARN_PREFIX):
                    unmatched += 1
                    if VERBOSE:
                        print(f'  {repo["nameWithOwner"]} matches no rule')
                continue
            project = projects.get(number)
            if not project or project["closed"]:
                print(f"link: project {number} not found or closed")
                continue
            MATCHED[repo["nameWithOwner"]] = number
            if VERBOSE:
                print(f'  {repo["nameWithOwner"]} -> project {number}')
            if not DRY_RUN:
                try:
                    graphql(LINK_REPOSITORY, project=project["id"], repository=repo["id"])
                except RuntimeError as error:  # GitHub refused; add its items by name instead
                    refused += 1
                    reason = error
                    continue
            linked += 1
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    print(f"link: {linked} repository(ies) {'would be linked' if DRY_RUN else 'linked'}")
    if refused:
        print(f"::warning::link: {refused} repository(ies) not linked, adding their items by name: {reason}")
    if unmatched:
        print(f"::warning::link: {unmatched} repository(ies) skipped, name matches no rule")


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


ITEM_SPRINT_QUERY = """
query($item: ID!) {
  node(id: $item) {
    ... on ProjectV2Item {
      fieldValueByName(name: "Sprint") {
        ... on ProjectV2ItemFieldIterationValue { iterationId }
      }
    }
  }
}"""


def current_sprint(project):
    """The project's Sprint field and the sprint running today, if any."""
    field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Sprint"), None)
    if not field:
        return None, None
    today = datetime.now(SPRINT_TZ).date()
    for sprint in field["configuration"]["iterations"]:
        start = date.fromisoformat(sprint["startDate"])
        if start <= today < start + timedelta(days=sprint["duration"]):
            return field, sprint
    return field, None


def add_pass(state):
    """Add issues/PRs created since the last pass to their linked projects."""
    now = datetime.now(timezone.utc)
    if "since" not in state:
        state["since"], state["done"] = iso(now), {}
        print("auto-add: starting from now")
        return
    since = datetime.strptime(state["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    window_start = iso(since - timedelta(seconds=ADD_OVERLAP_SECONDS))

    projects_by_repo = {}
    for project in graphql(LINKED_QUERY, org=ORG)["organization"]["projectsV2"]["nodes"]:
        if project["closed"]:
            continue
        for repo in project["repositories"]["nodes"]:
            projects_by_repo.setdefault(repo["nameWithOwner"], []).append(project)
        for repo_name, number in MATCHED.items():
            if number == project["number"] and repo_name not in projects_by_repo:
                projects_by_repo[repo_name] = [project]

    added = 0
    for repo_name, projects in projects_by_repo.items():
        owner, name = repo_name.split("/")
        repo = graphql(NEW_CONTENT_QUERY, owner=owner, name=name)["repository"]
        contents = repo["issues"]["nodes"]
        if ADD_PULL_REQUESTS:
            contents += repo["pullRequests"]["nodes"]
        for content in contents:
            if content["createdAt"] < window_start or content["id"] in state["done"]:
                continue
            status = (content.get("status") or {}).get("name")
            # A pull request has no issue status: one already merged or closed is done.
            stage = ISSUE_STAGE.get(status) or (
                "done" if content.get("state") in ("MERGED", "CLOSED") else None)
            for project in projects:
                added += 1
                if DRY_RUN:
                    continue
                item = graphql(ADD_ITEM, project=project["id"],
                               content=content["id"])["addProjectV2ItemById"]["item"]
                board = (item["fieldValueByName"] or {}).get("name")
                options = {o["name"]: o["id"] for o in (project["field"] or {}).get("options", [])}
                target = BOARD_FOR_STAGE.get(stage)
                untouched = board in (None, "To Do")
                if stage and untouched and BOARD_STAGE.get(board) != stage and target in options:
                    graphql(SET_BOARD, project=project["id"], item=item["id"],
                            field=project["field"]["id"], option=options[target])
                # Put the card in the running sprint unless someone already chose one.
                sprint_field, sprint = current_sprint(project)
                if sprint and stage != "done" and not graphql(
                        ITEM_SPRINT_QUERY, item=item["id"])["node"]["fieldValueByName"]:
                    graphql(SET_ITEM_SPRINT, project=project["id"], item=item["id"],
                            field=sprint_field["id"], iteration=sprint["id"])
            state["done"][content["id"]] = iso(now)

    # Forget handled items once they fall out of the look-back window.
    cutoff = iso(now - timedelta(seconds=2 * ADD_OVERLAP_SECONDS))
    state["done"] = {k: v for k, v in state["done"].items() if v >= cutoff}
    state["since"] = iso(now)
    print(f"auto-add: {added} item(s) {'would be added' if DRY_RUN else 'added'}")


def next_sprint_title(title, start):
    match = re.match(r"^(.*?)(\d+)$", title)
    return f"{match.group(1)}{int(match.group(2)) + 1}" if match else f"Sprint {start}"


def sprint_pass(state):
    """Start the week's sprint and carry unfinished items into it."""
    today = date.fromisoformat(TODAY) if TODAY else datetime.now(SPRINT_TZ).date()
    monday = today - timedelta(days=today.weekday())
    week = monday.isoformat()
    week_start = datetime.combine(monday - timedelta(days=7), datetime.min.time(), SPRINT_TZ)
    active_since = iso(week_start.astimezone(timezone.utc))

    for project in graphql(SPRINT_PROJECTS_QUERY, org=ORG)["organization"]["projectsV2"]["nodes"]:
        field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Sprint"), None)
        if project["closed"] or not field or state.get(project["id"]) == week:
            continue
        config = field["configuration"]
        sprints = config["completedIterations"] + config["iterations"]
        current = next((i for i in sprints if i["startDate"] == week), None)
        ended = max((i for i in sprints if i["startDate"] < week),
                    key=lambda i: i["startDate"], default=None)
        if ended is None or (date.fromisoformat(ended["startDate"])
                             + timedelta(days=ended["duration"]) > monday):
            state[project["id"]] = week  # never had a sprint, or one is still running
            continue

        items, after = [], None
        while True:
            page = graphql(SPRINT_ITEMS_QUERY, project=project["id"], after=after)["node"]["items"]
            items += [i for i in page["nodes"] if not i["isArchived"]]
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
        active = any(max(i["updatedAt"], (i["content"] or {}).get("updatedAt") or "") >= active_since
                     for i in items)
        if not active:
            print(f"sprint: project {project['number']}: no activity last week, skipped")
            state[project["id"]] = week
            continue

        carry = [i for i in items
                 if (i["sprint"] or {}).get("iterationId") == ended["id"]
                 and BOARD_STAGE.get((i["status"] or {}).get("name")) != "done"]
        title = current["title"] if current else next_sprint_title(ended["title"], week)
        verb = "would" if DRY_RUN else "did"
        print(f"sprint: project {project['number']}: {verb} "
              f"{'use' if current else 'create'} {title!r}, move {len(carry)} item(s)")
        if DRY_RUN:
            continue
        if not current:
            keep = [{k: i[k] for k in ("id", "title", "startDate", "duration")} for i in sprints]
            new = {"title": title, "startDate": week, "duration": config["duration"]}
            result = graphql(SET_SPRINTS, field=field["id"],
                             start=min(i["startDate"] for i in sprints),
                             duration=config["duration"], iterations=keep + [new])
            current = next(i for i in result["updateProjectV2Field"]["projectV2Field"]
                           ["configuration"]["iterations"] if i["startDate"] == week)
        for item in carry:
            graphql(SET_ITEM_SPRINT, project=project["id"], item=item["id"],
                    field=field["id"], iteration=current["id"])
        state[project["id"]] = week


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def main():
    snapshot, added, sprints = load_json(SNAPSHOT), load_json(ADDED), load_json(SPRINTS)
    print(f"dry run: {DRY_RUN}, snapshot entries: {len(snapshot)}")
    for i in range(ITERATIONS):
        if i:
            time.sleep(INTERVAL)
        if not i:
            try:
                link_pass()
            except Exception as error:  # keep syncing even if linking fails
                print(f"link: failed: {error}")
            try:
                sprint_pass(sprints)
            except Exception as error:  # keep syncing even if the sprint step fails
                print(f"sprint: failed: {error}")
            save_json(SPRINTS, sprints)
        add_pass(added)
        save_json(ADDED, added)
        sync_pass(snapshot)
        save_json(SNAPSHOT, snapshot)


if __name__ == "__main__":
    sys.exit(main())
