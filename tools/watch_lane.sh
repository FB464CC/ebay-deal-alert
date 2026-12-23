#!/bin/bash
# watch_lane.sh <workflow.yml> [dispatch args]: restart the OTHER lane if nothing of it has run for 2 min, and say so once.
# A run that is only "queued" doesn't count (12-07: GitHub never started run 47899765834 and eBay was dark 9 h).
# Disabled workflow or failed lookup = do nothing.
wf=$1; shift; R=$GITHUB_REPOSITORY; told=${TMPDIR:-/tmp}/told-$wf
# Ask the jobs, not the run: a working run can still be labelled "pending" (12-08, run 48010504589).
live() {
  local ids id n
  ids=$(gh run list -R "$R" -w "$wf" -L 5 --json databaseId,status --jq '.[] | select(.status != "completed") | .databaseId') || return 1
  for id in $ids; do
    n=$(gh api "repos/$R/actions/runs/$id/jobs" --jq '[.jobs[] | select(.status == "in_progress")] | length') || return 1
    [ "$n" = 0 ] || { echo 1; return; }
  done
  echo 0
}
[ "$(gh api "repos/$R/actions/workflows/$wf" --jq .state)" = active ] || exit 0
n=$(live) || exit 0; [ "$n" = 0 ] || { rm -f "$told"; exit 0; }
sleep "${WATCH_WAIT:-120}"
n=$(live) || exit 0; [ "$n" = 0 ] || exit 0
if gh workflow run "$wf" -R "$R" --ref main "$@"; then msg="$wf had stopped. Restarted it."; else msg="$wf has stopped and the restart FAILED."; fi
echo "$msg"; [ -e "$told" ] && exit 0
# 12-22: ntfy refused one GitHub machine for a whole run (429), so Telegram is the backup.
{ curl -fsS -m 10 -H "Title: Deal bot lane was down" -H "Priority: 4" -d "$msg" "https://ntfy.sh/${NTFY_TOPIC}" >/dev/null ||
  curl -fsS -m 10 -d "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=Deal bot lane was down: $msg" \
    "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" >/dev/null; } && touch "$told"
