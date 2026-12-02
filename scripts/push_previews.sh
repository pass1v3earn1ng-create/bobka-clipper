#!/usr/bin/env bash
# Pictures of the clips go to the "previews" branch (no videos), so they can be checked from anywhere.
# usage: scripts/push_previews.sh <dir> <folder name>   (BRANCH=scout … for another branch)
set -e
SRC="$1"; NAME="$2"; BRANCH="${BRANCH:-previews}"
[ -d "$SRC" ] && [ -n "$(ls -A "$SRC" 2>/dev/null)" ] || exit 0
git config user.name "clipper-bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
W=$(mktemp -d)
if git fetch -q --depth 1 origin "$BRANCH" 2>/dev/null; then
  git worktree add -q --detach "$W/pv" FETCH_HEAD
  cd "$W/pv"
  git checkout -q -B "$BRANCH"
else
  git worktree add -q --detach "$W/pv" HEAD
  cd "$W/pv"
  git checkout -q --orphan "$BRANCH"
  git rm -rfq . >/dev/null 2>&1 || true
fi
mkdir -p "$NAME"
cp -r "$SRC"/. "$NAME"/
# keep the newest 40 batches
ls -1d */ 2>/dev/null | sort | head -n -40 | xargs -r git rm -rq -- || true
git add -A
git commit -qm "$BRANCH $NAME" || exit 0
for i in 1 2 3; do
  git push -q origin "$BRANCH" && exit 0
  git fetch -q --depth 1 origin "$BRANCH" && git rebase -q FETCH_HEAD || true
done
exit 1
