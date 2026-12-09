#!/usr/bin/env bash
# The "Fetch transcripts" step of .github/workflows/refresh-transcripts.yml, kept here so it can be tested.
# Reads the workflow inputs from the environment: REGENERATE, VIDEO_IDS, LIMIT, OFFSET and DAYS.
#
# Every input that was given is passed to transcripts.py, so its own checks reject combinations it does not
# support (video_ids with limit or offset, no selection) instead of the step dropping them silently.
# When a regeneration batch wrote what it could but some videos kept their old file (transcripts.py exits 3,
# or 4 when it stopped early on an error every video would hit), the step succeeds and writes partial=true to
# $GITHUB_OUTPUT, so the workflow still opens the PR with the videos that were regenerated and fails the job
# afterwards. Any other failure fails the step at once.
set -euo pipefail

PYTHON="${PYTHON:-python}"
OFFSET="${OFFSET:-0}"

if [ "${REGENERATE:-false}" = "true" ]; then
  args=(--regenerate)
  if [ -n "${VIDEO_IDS:-}" ]; then
    # The "=" form, because some video IDs start with "-" and would be read as an option.
    args+=("--video-ids=$VIDEO_IDS")
  fi
  if [ -n "${LIMIT:-}" ]; then
    args+=(--limit "$LIMIT")
  fi
  if [ "$OFFSET" != "0" ]; then
    args+=(--offset "$OFFSET")
  fi
  status=0
  "$PYTHON" transcripts.py "${args[@]}" || status=$?
  # 3: some videos failed or were not reached; 4: the batch stopped early on an error every video would hit.
  # Either way the files already rewritten are kept: open the PR with them, then fail the job.
  if [ "$status" -eq 3 ] || [ "$status" -eq 4 ]; then
    echo "partial=true" >> "${GITHUB_OUTPUT:-/dev/null}"
  elif [ "$status" -ne 0 ]; then
    exit "$status"
  fi
else
  if [ -n "${VIDEO_IDS:-}" ] || [ -n "${LIMIT:-}" ] || [ "$OFFSET" != "0" ]; then
    echo "video_ids, limit and offset only work with regenerate" >&2
    exit 2
  fi
  "$PYTHON" transcripts.py --days "${DAYS:-14}"
fi
