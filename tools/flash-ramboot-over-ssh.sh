#!/bin/bash
# The legacy updater could remove the still-mounted FAT on its error path.
# Keep this filename as a refusal for existing automation during migration.
printf "%s\n" "ABORT: legacy SSH updater disabled; no validated inactive medium or release writer is available." >&2
exit 2
