#!/usr/bin/env bash
# Shared shell safeguard for the project rules:
#   1. use a verified ticket branch or a bounded edit explicitly allowed by policy
#   2. start new ticket branches through ticket-flow.py and finish the active ticket first
#   5. push or open a pull request only after HEAD passed review
#   6. apply the configured pull request title convention
#   7. merge only while the owner's approval stands (git config workflow.mergeApproval)
#   9. plan, spec and design markdown files live in docs/work-items/
#  10. implementation changes pass the configured checks before push or pull request
# Checked before file edits, `git commit`, `git push`, `gh pr create` and
# `gh pr merge`, in the checkout the action targets (file directory or the
# command's working directory). A detached HEAD (rebase, bisect) is not judged.
# GitHub protects main independently of these local agent hooks.

block() { echo "Blocked: $1" >&2; exit 2; }

command -v jq >/dev/null || block "the workflow hook needs jq."
input=$(cat)
project=${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null)}
[ -n "$project" ] || exit 0
tool=$(jq -r '.tool_name // ""' <<<"$input") || block "the workflow hook could not read the tool call."
project_common=$(git -C "$project" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || exit 0
flow="$(cd "$(dirname "$0")" && pwd)/ticket-flow.py"
inventory_guard="$(cd "$(dirname "$0")" && pwd)/inventory-guard.py"

# Only the normalized host validator supplies this exact path.
small_edit_target=""
[[ ${1:-} == --small-edit ]] && small_edit_target=${2:-}

# checkout_of <dir>: prints the checkout root when <dir> belongs to this project.
checkout_of() {
  local dir=$1
  while [ ! -d "$dir" ] && [ "$dir" != "/" ]; do dir=$(dirname "$dir"); done
  [ "$(git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" = "$project_common" ] || return 1
  git -C "$dir" rev-parse --show-toplevel 2>/dev/null
}

# Commands count only at the start of a line or after ; & | ( — not inside text.
start='(^|[;&|(][[:space:]]*|'$'\n''[[:space:]]*)'
git_opts='([[:space:]]+-[cC][[:space:]]+[^[:space:]]+)*'
end='([[:space:];&|)]|$)'   # whole command words only (not commit-graph, commit-tree)

case $tool in
  Edit|Write|MultiEdit|NotebookEdit)
    path=$(jq -r '.tool_input.file_path // .tool_input.notebook_path // ""' <<<"$input")
    repo=$(checkout_of "$(dirname "$path")") || exit 0
    # Rule 9: a new markdown file with a plan/spec/design word in its name lives in
    # docs/work-items/ or docs/plans/. Existing files can still be edited.
    raw_rel=${path#"$repo"/}; [[ $raw_rel == /* ]] && raw_rel=${path#"$project"/}   # repo path may be symlink-resolved
    edits_path=$raw_rel
    if [ -n "$small_edit_target" ] && [ "$path" = "$small_edit_target" ]; then
      small_edit=y
    fi
    rel=$(tr '[:upper:]' '[:lower:]' <<<"$raw_rel")
    name=$(basename "$rel")
    approved_plan=""
    IFS=: read -ra plan_dirs <<<"docs/work-items:docs/plans:${WORKFLOW_PLAN_PATHS:-}"
    for plan_dir in "${plan_dirs[@]}"; do
      plan_dir=$(tr '[:upper:]' '[:lower:]' <<<"${plan_dir%/}")
      [[ -n $plan_dir && $rel == "$plan_dir"/* ]] && approved_plan=y
    done
    if [ ! -e "$path" ] && [ -z "$approved_plan" ] && [[ $name == *.md && $name =~ (^|[-_.[:space:]])(plans?|specs?|designs?)([-_.[:space:]]|$) ]]; then
      block "plans and specs must use an approved project directory. Write it there instead of $path"
    fi ;;
  Bash)
    command=$(jq -r '.tool_input.command // ""' <<<"$input")
    [[ $command =~ ${start}git${git_opts}[[:space:]]+commit${end} ]] && commits=y
    [[ $command =~ ${start}(git${git_opts}[[:space:]]+push|gh[[:space:]]+pr[[:space:]]+create)${end} ]] && publishes=y
    [[ $command =~ ${start}gh[[:space:]]+pr[[:space:]]+create${end} ]] && creates=y
    [[ $command =~ ${start}gh[[:space:]]+pr[[:space:]]+merge${end} ]] && merges=y
    branch_create="^[[:space:]]*git${git_opts}[[:space:]]+(switch|checkout|worktree[[:space:]]+add)[[:space:]]+(.*)"
    # Check each simple command so "switch main && switch -c ..." is covered too.
    while IFS= read -r branch_args; do
      [[ $branch_args =~ ^[[:space:]]*git${git_opts}[[:space:]] ]] || continue
      branch_dir=$(jq -r '.tool_cwd // .cwd // ""' <<<"$input")
      branch_dir=${branch_dir:-$project}
      if [[ $branch_args =~ [[:space:]]-C[[:space:]]+([^[:space:]]+) ]]; then
        c=${BASH_REMATCH[1]}
        [[ $c == /* ]] && branch_dir=$c || branch_dir=$branch_dir/$c
      fi
      checkout_of "$branch_dir" >/dev/null || continue
      custom_create="(^|[[:space:]])(-[cCbB]|--create|--force-create)[[:space:]=]+[\"']?([A-Za-z0-9_./-]+)[\"']?($|[[:space:]])"
      if [[ $branch_args =~ $branch_create ]] && [[ ${BASH_REMATCH[3]} =~ $custom_create ]]; then
        destination=${BASH_REMATCH[3]}
        if (cd "$branch_dir" && python3 -B "$flow" match-branch-name "$destination" >/dev/null 2>&1); then
          block "start $destination from the source branch with: python3 \"$flow\" start $destination"
        fi
      fi
      named_branch="^[[:space:]]*git${git_opts}[[:space:]]+branch[[:space:]]+(-[fF][[:space:]]+)?[\"']?([A-Za-z0-9_./-]+)[\"']?($|[[:space:]])"
      if [[ $branch_args =~ $named_branch ]]; then
        destination=${BASH_REMATCH[3]}
        if (cd "$branch_dir" && python3 -B "$flow" match-branch-name "$destination" >/dev/null 2>&1); then
          block "start $destination from the source branch with: python3 \"$flow\" start $destination"
        fi
      fi
    done < <(tr ';&|' '\n' <<<"$command")
    # Rule 7: merging needs the owner's approval, standing unless withdrawn in chat.
    if [ -n "${merges:-}" ] && [ "$(git -C "$project" config --get workflow.mergeApproval)" = withdrawn ]; then
      block "the owner withdrew merge approval. Ask for explicit approval; when it is given, run: git config workflow.mergeApproval standing"
    fi
    if [ -n "${merges:-}" ]; then
      merge_target="${start}gh[[:space:]]+pr[[:space:]]+merge[[:space:]]+([0-9]+)${end}"
      pr_number=""
      [[ $command =~ $merge_target ]] && pr_number=${BASH_REMATCH[2]}
      (cd "$project" && python3 -B "$flow" guard-merge "$pr_number") || exit 2
    fi
    [[ -n ${commits:-} || -n ${publishes:-} ]] || exit 0
    # Judge the checkout named by `git -C <dir>`, else the command's working directory.
    dir=$(jq -r '.cwd // ""' <<<"$input"); dir=${dir:-$project}
    if [[ $command =~ git[[:space:]]+-C[[:space:]]+([^[:space:];&|]+) ]]; then
      c=${BASH_REMATCH[1]}; [[ $c == /* ]] && dir=$c || dir=$dir/$c
    fi
    repo=$(checkout_of "$dir") || exit 0 ;;
  *) exit 0 ;;
esac

branch=$(git -C "$repo" branch --show-current)
if [ -z "$branch" ]; then
  # Detached HEAD (rebase, bisect, cherry-pick): edits and commits are allowed, publishing is not.
  [ -z "${publishes:-}" ] || block "push and open pull requests from the ticket branch, not a detached HEAD."
  exit 0
fi
if [ -z "${small_edit:-}" ]; then
  if ! key=$(cd "$repo" && python3 -B "$flow" branch-key "$branch" 2>&1); then
    printf '%s\n' "$key" >&2
    block "branch '$branch' has no verified ticket association. Use an existing ticket or create one, then start its branch with python3 \"$flow\" start <branch>"
  fi
  (cd "$repo" && python3 -B "$flow" check-branch "$branch") || exit 2
  (cd "$repo" && python3 -B "$flow" guard "$branch") || exit 2
  selected_key=$(cd "$repo" && python3 -B "$flow" key 2>/dev/null) && key=$selected_key
else
  (cd "$repo" && python3 -B "$flow" guard-small-edit "$branch") || exit 2
fi
if [ -n "${edits_path:-}" ] && [ -f "$inventory_guard" ]; then
  (cd "$repo" && python3 -B "$inventory_guard" check --branch "$branch" --path "$edits_path" --mode "${WORKFLOW_SCOPE_MODE:-block}") || exit 2
fi
if [ -n "${commits:-}" ] && [ -f "$inventory_guard" ]; then
  while IFS= read -r staged_path; do
    [ -n "$staged_path" ] || continue
    (cd "$repo" && python3 -B "$inventory_guard" check --branch "$branch" --path "$staged_path" --mode "${WORKFLOW_SCOPE_MODE:-block}") || exit 2
  done < <(git -C "$repo" diff --cached --name-only)
fi

# Rule 2: where the branch was created locally, that point must be on main.
# Branches already on origin, renamed, or with an expired reflog are not judged.
main=$(git -C "$repo" rev-parse -q --verify "origin/${WORKFLOW_BASE_BRANCH:-main}" || git -C "$repo" rev-parse -q --verify "${WORKFLOW_BASE_BRANCH:-main}")
created=$(git -C "$repo" reflog show --format='%H %gs' "refs/heads/$branch" | tail -n 1)
if [[ $created == *" branch: Created from "* ]] && [ -n "$main" ] \
   && ! git -C "$repo" rev-parse -q --verify "refs/remotes/origin/$branch" >/dev/null \
   && ! git -C "$repo" merge-base --is-ancestor "${created%% *}" "$main"; then
  block "branch '$branch' was not cut from the source branch. Create the ticket branch from the source branch and move the work there."
fi

if [ -n "${publishes:-}" ]; then
  if [ -f "$inventory_guard" ] && [ -n "$main" ]; then
    while IFS= read -r diff_path; do
      [ -n "$diff_path" ] || continue
      (cd "$repo" && python3 -B "$inventory_guard" check --branch "$branch" --path "$diff_path" --mode "${WORKFLOW_SCOPE_MODE:-block}") || exit 2
    done < <(git -C "$repo" diff --name-only "$main...HEAD")
  fi
  head=$(git -C "$repo" rev-parse HEAD)
  # Rule 5: push or open a pull request only after the confirming review of HEAD.
  [ "$(git -C "$repo" config --get "branch.$branch.reviewed")" = "$head" ] \
    || block "HEAD $head has not passed review. Run the review loop, then record it: git config branch.$branch.reviewed $head"
  # Rule 10: implementation changes need the configured checks to pass on HEAD.
  if [ -n "$main" ] && git -C "$repo" diff --name-only "$main...HEAD" \
      | grep -qE '^(packages/|plugins/|skills/|fixtures/|scripts/|plugin\.json$|package\.json$|tsconfig[^/]*\.json$|[^/]+\.config\.[cm]?[jt]s$)'; then
    [ "$(git -C "$repo" config --get "branch.$branch.checked")" = "$head" ] \
      || block "this branch changes implementation and HEAD $head has not passed the checks. Run the project checks, then record it: git config branch.$branch.checked $head"
  fi
fi

# Rule 6: the pull request title starts with the ticket key (it becomes the squash commit title).
if [ -n "${creates:-}" ]; then
  title_re="[[:space:]](--title|-t)(=|[[:space:]]+)(\"([^\"]*)\"|'([^']*)'|([^[:space:]]+))"
  [[ $command =~ $title_re ]] && title=${BASH_REMATCH[4]}${BASH_REMATCH[5]}${BASH_REMATCH[6]}
  (cd "$repo" && python3 -B "$flow" check-pr-title --key "$key" --title "${title:-}" >/dev/null) \
    || block "open the pull request with a title matching the selected convention for $key"
fi
exit 0
