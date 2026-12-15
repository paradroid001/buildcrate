#!/bin/sh
set -e

python3 /buildctrl/container_setup.py check
PYTHONPATH="/${PYTHONPATH:+:$PYTHONPATH}" python3 -c 'from buildctrl.projects import restore_projects; restore_projects()'
exec "$@"
