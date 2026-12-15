#!/usr/bin/env bash
# Project Status -> issue status, for items whose project Status changed recently.
#
# People drag cards on the project board; there is no Actions trigger for that,
# so this runs on a schedule. Both sides are compared by group, so an issue is
# only written when it disagrees with the board on the stage of work. The
# opposite direction (issue status -> project) runs per repo on `status_changed`.
#
# Env:
#   GH_TOKEN          token with `project` and `repo` scopes
#   ORG               organization login (default: wokaio)
#   PROJECTS          space-separated project numbers
#   LOOKBACK_MINUTES  only items whose Status changed within this window (default: 20)
#   DRY_RUN           "true" logs planned changes without writing (default: true)
#   VERBOSE           "true" logs each issue; leave off where logs are public,
#                     since refs and statuses of private repos would show (default: false)
set -euo pipefail

ORG=${ORG:-wokaio}
PROJECTS=${PROJECTS:?set PROJECTS, e.g. "3 9 11 12"}
LOOKBACK_MINUTES=${LOOKBACK_MINUTES:-20}
DRY_RUN=${DRY_RUN:-true}
VERBOSE=${VERBOSE:-false}

since=$(date -u -d "-${LOOKBACK_MINUTES} minutes" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
  || date -u -v-"${LOOKBACK_MINUTES}"M +%Y-%m-%dT%H:%M:%SZ)
echo "Project Status changes since $since (dry run: $DRY_RUN)"

# Shared by both directions: which stage of work a status means.
GROUPS_JQ='
  def project_group: {"To Do":"todo","In Progress":"doing","Resolved":"review","Testing":"review","Done":"done"}[.];
  def issue_group: {"Draft":"todo","Backlog":"todo","Todo":"todo","In progress":"doing","In review":"review","Done":"done","Not planned":"done","Duplicate":"done"}[.];
  def issue_target: {"todo":"Todo","doing":"In progress","review":"In review","done":"Done"}[.];
'

changed=0
for number in $PROJECTS; do
  # One TSV row per issue whose project Status changed recently and whose
  # issue status is in a different group.
  rows=$(gh api graphql --paginate -F number="$number" -f org="$ORG" -f query='
    query($org: String!, $number: Int!, $endCursor: String) {
      organization(login: $org) {
        projectV2(number: $number) {
          items(first: 100, after: $endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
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
    }' | jq -r --arg since "$since" "$GROUPS_JQ"'
      .data.organization.projectV2.items.nodes[]
      | select(.content.id and .content.status != null)
      | select((.fieldValueByName.updatedAt // "") >= $since)
      # The issue changed after the board did (e.g. an agent set its status):
      # the newer change wins, and the per-repo workflow already synced it.
      | select(.fieldValueByName.updatedAt > .content.updatedAt)
      | (.fieldValueByName.name | project_group) as $g
      | select($g != null and (.content.status.name | issue_group) != $g)
      | ($g | issue_target) as $want
      | [ .content.id,
          "\(.content.repository.nameWithOwner)#\(.content.number)",
          .fieldValueByName.name,
          .content.status.name,
          $want,
          (.content.repository.planningStatuses.nodes[] | select(.name == $want) | .id) ]
      | @tsv')

  project_changed=0
  while IFS=$'\t' read -r issue_id ref project_status issue_status want status_id; do
    [ -n "$issue_id" ] || continue
    if [ "$VERBOSE" = "true" ]; then
      echo "project $number $ref: board '$project_status', issue '$issue_status' -> '$want'"
    fi
    project_changed=$((project_changed + 1))
    if [ "$DRY_RUN" != "true" ]; then
      gh api graphql -f query='
        mutation($issue: ID!, $status: ID!) {
          setIssueStatus(input: { issueId: $issue, statusId: $status }) { issue { number } }
        }' -f issue="$issue_id" -f status="$status_id" >/dev/null
    fi
  done <<< "$rows"
  echo "project $number: $project_changed issue(s)"
  changed=$((changed + project_changed))
done

echo "$changed issue(s) $([ "$DRY_RUN" = "true" ] && echo "would change" || echo "changed")"
