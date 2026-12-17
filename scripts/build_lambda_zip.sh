#!/usr/bin/env bash
# Lightweight AWS Lambda (Python 3.13) deployment package builder.
# Owner: Natnael Sebhat
#
# TODO: Implement packaging steps (without Docker) keeping unzipped bundle < 250 MB:
#   1. Create a clean temporary build directory (e.g. build/lambda_pkg).
#   2. Install ONLY runtime dependencies from requirements.txt targeting
#      manylinux2014_x86_64 and Python 3.13 (--only-binary=:all:) — omit boto3
#      (preinstalled in AWS Lambda Python 3.13) and omit requirements-dev.txt.
#   3. Copy app/, adapters/, and modules/ into the build directory (excluding __pycache__).
#   4. Strip tests/dist-info bloat if needed, verify unzipped size < 250 MB, and zip to suqai_lambda.zip.
set -euo pipefail

echo "TODO: implement build_lambda_zip.sh"
exit 1
