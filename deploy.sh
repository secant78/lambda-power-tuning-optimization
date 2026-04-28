#!/usr/bin/env bash
# deploy.sh — Build, package, and deploy Assignment 16 to AWS
# Usage: ./deploy.sh [STACK_NAME] [REGION] [MEMORY_MB]
# Example: ./deploy.sh lambda-power-tuning us-east-1 512

set -euo pipefail

STACK_NAME="${1:-lambda-power-tuning}"
REGION="${2:-us-east-1}"
MEMORY_MB="${3:-128}"
ARTIFACT_BUCKET="${STACK_NAME}-artifacts-$(aws sts get-caller-identity --query Account --output text)"

echo "==> Stack      : $STACK_NAME"
echo "==> Region     : $REGION"
echo "==> Memory (MB): $MEMORY_MB"

# ── Create artifact bucket if it doesn't exist ────────────────────────────
echo ""
echo "[1/5] Ensuring artifact bucket exists..."
if ! aws s3 ls "s3://$ARTIFACT_BUCKET" --region "$REGION" &>/dev/null; then
  aws s3 mb "s3://$ARTIFACT_BUCKET" --region "$REGION"
  echo "      Created s3://$ARTIFACT_BUCKET"
else
  echo "      Found   s3://$ARTIFACT_BUCKET"
fi

# ── Install dependencies into package/ ───────────────────────────────────
echo ""
echo "[2/5] Installing Python dependencies..."
rm -rf package/
pip install aws-xray-sdk -t package/ --quiet
cp lambda_unoptimized.py lambda_optimized.py package/

# ── Package (uploads to S3 and rewrites template) ────────────────────────
echo ""
echo "[3/5] Packaging CloudFormation template..."
aws cloudformation package \
  --template-file infrastructure.yaml \
  --s3-bucket "$ARTIFACT_BUCKET" \
  --output-template-file infrastructure.packaged.yaml \
  --region "$REGION"

# ── Deploy ────────────────────────────────────────────────────────────────
echo ""
echo "[4/5] Deploying stack..."
aws cloudformation deploy \
  --template-file infrastructure.packaged.yaml \
  --stack-name "$STACK_NAME" \
  --capabilities CAPABILITY_NAMED_IAM \
  --region "$REGION" \
  --parameter-overrides \
    ProjectName="$STACK_NAME" \
    LambdaMemorySize="$MEMORY_MB" \
  --no-fail-on-empty-changeset

# ── Fetch outputs ─────────────────────────────────────────────────────────
echo ""
echo "[5/5] Stack outputs:"
aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" \
  --region "$REGION" \
  --query "Stacks[0].Outputs[*].[OutputKey,OutputValue]" \
  --output table

BUCKET=$(aws cloudformation describe-stacks \
  --stack-name "$STACK_NAME" --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" \
  --output text)

echo ""
echo "==> Next: upload test data"
echo "    python generate_test_data.py --bucket $BUCKET"
echo ""
echo "==> Then: run the benchmark"
echo "    python benchmark.py --stack $STACK_NAME --region $REGION"
