#!/usr/bin/env bash
# Build suqai_lambda.zip for AWS Lambda (Python 3.13) without Docker.
set -euo pipefail
cd "$(dirname "$0")/.."
rm -rf build/lambda_pkg suqai_lambda.zip
mkdir -p build/lambda_pkg
grep -vi '^boto3' requirements.txt > build/runtime.txt
python -m pip install -r build/runtime.txt -t build/lambda_pkg \
  --platform manylinux2014_x86_64 --python-version 3.13 --implementation cp --only-binary=:all:
cp -r app adapters modules build/lambda_pkg/
find build/lambda_pkg -name '__pycache__' -type d -prune -exec rm -rf {} +
(cd build/lambda_pkg && zip -qr ../../suqai_lambda.zip .)
echo "Built suqai_lambda.zip"
