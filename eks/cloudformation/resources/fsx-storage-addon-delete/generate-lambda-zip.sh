#!/bin/bash
# Packages the FSx storage add-on delete-with-cluster Lambda. No third-party dependencies (boto3 is in the runtime).
set -euo pipefail
cd "$(dirname "$0")"
rm -f ../artifacts/fsx-storage-addon-delete-lambda-function.zip
(cd lambda_function && zip -q ../../artifacts/fsx-storage-addon-delete-lambda-function.zip lambda_function.py)
