#!/bin/sh
# Start the booth (or one of its helpers) with its few dependencies, without the Runtime's.
#
#   tools/mpd_receipt/run.sh [booth options]              # python -m tools.mpd_receipt
#   tools/mpd_receipt/run.sh fake_runtime [options]       # pretend duck
#   tools/mpd_receipt/run.sh fake_midi [options]          # pretend MPD218
#
# MPD_PYTHON picks the interpreter (default: the system python3).
set -eu
cd "$(dirname "$0")/../.."
MODULE=tools.mpd_receipt
case "${1:-}" in
  fake_runtime|fake_midi|receipt) MODULE="tools.mpd_receipt.$1"; shift ;;
esac
exec uv run --no-project --python "${MPD_PYTHON:-python3}" \
  --with-requirements tools/mpd_receipt/requirements.txt \
  python -m "$MODULE" "$@"
