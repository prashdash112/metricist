#!/bin/sh
# Entry point for the demo's metricist service.
set -eu
python /demo/fixtures.py /data/fixtures.json
metricist db upgrade
exec metricist serve --host 0.0.0.0
