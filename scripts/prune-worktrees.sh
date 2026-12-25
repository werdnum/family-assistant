#!/bin/bash
# Remove idle git worktrees of this repository, and the local-disk deps that
# scripts/link-local-deps.sh made for checkouts that no longer exist.
#
# A worktree is removed only when all of these hold:
#   - it is not the main checkout and is not locked (an active Claude Code
#     session locks its worktree);
#   - it has no uncommitted changes and no untracked, non-ignored files;
#   - git has not touched it for --min-idle-hours (default 12);
#   - its branch's pull request is merged or closed, or, with no pull request,
#     HEAD is already contained in origin/main.
# A worktree whose status or last activity cannot be read is kept.
# Before removal HEAD is saved as refs/worktree-backups/<name> whenever it is
# not in origin/main, so committed work stays recoverable after the branch is
# deleted. Dry run by default; pass --apply to act. A dry run still fetches
# origin/main, so that it judges worktrees against the same main --apply would.
set -euo pipefail

apply=false
min_idle_hours=12
while [ $# -gt 0 ]; do
    case "$1" in
    --apply) apply=true ;;
    --min-idle-hours)
        min_idle_hours="$2"
        shift
        ;;
    *)
        echo "usage: $0 [--apply] [--min-idle-hours N]" >&2
        exit 2
        ;;
    esac
    shift
done
case "$min_idle_hours" in
"" | *[!0-9]*)
    echo "$0: --min-idle-hours must be a whole number, not '$min_idle_hours'" >&2
    exit 2
    ;;
esac

main_root="$(dirname "$(cd "$(git rev-parse --git-common-dir)" && pwd)")"
repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
git -C "$main_root" fetch -q origin main
now="$(date +%s)"

# Without --force git makes its own last check, and refuses a worktree that was
# locked or changed since it was listed. If git fails, whatever is left stays: on
# the macOS VM's virtiofs share its recursive delete sometimes stops partway with
# "Directory not empty", which looks the same from here as a refusal.
remove_worktree() {
    git -C "$main_root" worktree remove "$1"
}

# When git last moved this worktree's HEAD (checkout, commit or reset), in epoch
# seconds; fails if that is not recorded. The index is no signal, since any
# `git status` rewrites it. The entry's own time is %gd: %ct is the commit's,
# which is old for a fresh checkout of an old commit. The file is checked first
# because git silently reads the branch's reflog when HEAD's is empty or missing.
last_activity() {
    local git_dir entry
    git_dir="$(git -C "$1" rev-parse --absolute-git-dir)" || return 1
    [ -s "$git_dir/logs/HEAD" ] || return 1
    entry="$(git -C "$1" log -g -1 --date=unix --format=%gd HEAD)" || return 1
    entry="${entry#HEAD@\{}"
    entry="${entry%\}}"
    case "$entry" in
    "" | *[!0-9]*) return 1 ;;
    esac
    echo "$entry"
}

run() {
    if [ "$apply" = true ]; then "$@"; else echo "    would run: $*"; fi
}

git -C "$main_root" worktree list --porcelain | awk '
/^worktree /{sub(/^worktree /, ""); path = $0}
BEGIN{branch = "-"; locked = "no"}
/^branch /{branch = $2; sub("refs/heads/", "", branch)}
/^locked/{locked = "yes"}
/^$/{print path "\t" branch "\t" locked; branch = "-"; locked = "no"}' |
    while IFS=$'\t' read -r path branch locked; do
        [ "$path" = "$main_root" ] && continue
        [ "$branch" = "-" ] && branch=""
        name="$(basename "$path")"
        if [ ! -d "$path" ]; then
            echo "gone:  $path"
            continue
        fi
        if [ "$locked" = "yes" ]; then
            echo "keep:  $name (locked)"
            continue
        fi
        # Without its .git file, git run here would answer for whatever
        # repository encloses the directory.
        if [ ! -f "$path/.git" ] ||
            ! changes="$(git -C "$path" --no-optional-locks status --porcelain --untracked-files=normal)"; then
            echo "keep:  $name (cannot read its status)"
            continue
        fi
        if [ -n "$changes" ]; then
            echo "keep:  $name (uncommitted changes)"
            continue
        fi
        if ! active_at="$(last_activity "$path")"; then
            echo "keep:  $name (cannot tell when it was last active)"
            continue
        fi
        idle_hours=$(((now - active_at) / 3600))
        if [ "$idle_hours" -lt "$min_idle_hours" ]; then
            echo "keep:  $name (active ${idle_hours}h ago)"
            continue
        fi
        head="$(git -C "$path" rev-parse HEAD)"
        in_main=false
        git -C "$path" merge-base --is-ancestor "$head" origin/main && in_main=true
        pr_states=""
        if [ -n "$branch" ]; then
            pr_states="$(gh pr list -R "$repo" --head "$branch" --state all --json state -q '[.[].state] | join(",")')"
        fi
        case "$pr_states" in
        *OPEN*)
            echo "keep:  $name (open PR on $branch)"
            continue
            ;;
        "")
            if [ "$in_main" = false ]; then
                echo "keep:  $name (commits not in main and no PR)"
                continue
            fi
            ;;
        esac
        echo "prune: $name (${branch:-detached}, PR: ${pr_states:-none}, idle ${idle_hours}h)"
        if [ "$in_main" = false ]; then
            run git -C "$main_root" update-ref "refs/worktree-backups/$name" "$head"
        fi
        if ! run remove_worktree "$path"; then
            echo "    git did not remove $path; leaving its branch and anything still there" >&2
            continue
        fi
        if [ -n "$branch" ]; then
            run git -C "$main_root" branch -q -D "$branch"
        fi
    done

run git -C "$main_root" worktree prune

deps_root="${FA_LOCAL_DEPS_DIR:-$HOME/.cache/fa-worktree-deps}"
if [ -d "$deps_root/checkouts" ]; then
    for dir in "$deps_root/checkouts"/*/; do
        [ -f "$dir/checkout-path" ] || continue
        checkout="$(cat "$dir/checkout-path")"
        # In a dry run the worktrees above still exist, so this lists only deps
        # that are already orphaned.
        if [ ! -d "$checkout" ]; then
            echo "prune deps: $dir ($checkout is gone)"
            run rm -rf "$dir"
        fi
    done
fi
if [ -d "$deps_root/npm-templates" ]; then
    in_use="$(cat "$deps_root"/checkouts/*/node_modules.lock-key 2>/dev/null || true)"
    for template in "$deps_root/npm-templates"/*/; do
        key="$(basename "$template")"
        if ! grep -qx "$key" <<<"$in_use"; then
            echo "prune npm template: $key (no checkout uses it)"
            run rm -rf "$template"
        fi
    done
fi
