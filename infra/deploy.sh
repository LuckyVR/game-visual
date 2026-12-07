#!/bin/bash
# Admin only: create or update the game-visual upload backend in the team AWS account.
#   S3 bucket (private, public access blocked, TLS only, SSE-S3), Lambda presign function + function URL.
# Idempotent. Usage: GV_AWS_ACCOUNT=<account id> AWS_PROFILE=<admin profile> bash infra/deploy.sh
# The upload key is never in the repo: it comes from GV_UPLOAD_KEY or the admin's ~/.game-visual/config.json.
# Key rotation: GV_UPLOAD_KEY=<new key> GV_EXTRA_KEY_SHA256=<sha256 of the old key> bash infra/deploy.sh, share the
# new key (developers re-run gv.py install --key <new key>), later re-run without GV_EXTRA_KEY_SHA256.
set -euo pipefail
cd "$(dirname "$0")/.."
REGION=us-east-2
BUCKET=${GV_BUCKET:-luckyvr-game-visual-data}
FN=game-visual-presign
ROLE=game-visual-presign-lambda
TAGS='Project=game-visual,ManagedBy=atlas-br1'
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
WANT=${GV_AWS_ACCOUNT:?set GV_AWS_ACCOUNT to the team AWS account id}
[ "$ACCOUNT" = "$WANT" ] || { echo "wrong account $ACCOUNT (want $WANT)"; exit 2; }

KEY=${GV_UPLOAD_KEY:-$(python3 -c 'import json,os;print(json.load(open(os.path.expanduser("~/.game-visual/config.json"))).get("upload_key",""))' 2>/dev/null)}
[ -n "$KEY" ] || { echo "no upload key: set GV_UPLOAD_KEY or upload_key in ~/.game-visual/config.json"; exit 2; }
KEYHASH=$(printf '%s' "$KEY" | sha256sum | cut -d' ' -f1)
[ -n "${GV_EXTRA_KEY_SHA256:-}" ] && KEYHASH="$KEYHASH,$GV_EXTRA_KEY_SHA256"

# --- bucket
if ! aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  aws s3api create-bucket --bucket "$BUCKET" --region $REGION --create-bucket-configuration LocationConstraint=$REGION >/dev/null
  echo "created bucket $BUCKET"
fi
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-ownership-controls --bucket "$BUCKET" --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-bucket-encryption --bucket "$BUCKET" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BucketKeyEnabled":true}]}'
aws s3api put-bucket-policy --bucket "$BUCKET" --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"TlsOnly\",\"Effect\":\"Deny\",\"Principal\":\"*\",\"Action\":\"s3:*\",\"Resource\":[\"arn:aws:s3:::$BUCKET\",\"arn:aws:s3:::$BUCKET/*\"],\"Condition\":{\"Bool\":{\"aws:SecureTransport\":\"false\"}}}]}"
aws s3api put-bucket-lifecycle-configuration --bucket "$BUCKET" --lifecycle-configuration \
  '{"Rules":[{"ID":"abort-mpu","Status":"Enabled","Filter":{"Prefix":""},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":7}}]}'
aws s3api put-bucket-tagging --bucket "$BUCKET" --tagging 'TagSet=[{Key=Project,Value=game-visual},{Key=ManagedBy,Value=atlas-br1}]'

# --- role
if ! aws iam get-role --role-name $ROLE >/dev/null 2>&1; then
  aws iam create-role --role-name $ROLE --tags Key=Project,Value=game-visual Key=ManagedBy,Value=atlas-br1 \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
  aws iam attach-role-policy --role-name $ROLE --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "created role $ROLE"; sleep 10
fi
aws iam put-role-policy --role-name $ROLE --policy-name s3-upload-only --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[
 {\"Effect\":\"Allow\",\"Action\":\"s3:PutObject\",\"Resource\":[\"arn:aws:s3:::$BUCKET/blobs/*\",\"arn:aws:s3:::$BUCKET/events/*\"]},
 {\"Effect\":\"Allow\",\"Action\":\"s3:GetObject\",\"Resource\":[\"arn:aws:s3:::$BUCKET/blobs/*\",\"arn:aws:s3:::$BUCKET/events/*\"]},
 {\"Effect\":\"Allow\",\"Action\":\"s3:ListBucket\",\"Resource\":\"arn:aws:s3:::$BUCKET\",\"Condition\":{\"StringLike\":{\"s3:prefix\":\"blobs/*\"}}}]}"
ROLE_ARN=$(aws iam get-role --role-name $ROLE --query Role.Arn --output text)

# --- function
TMPZ=$(mktemp -d)/fn.zip
(cd infra && python3 -c "import zipfile;z=zipfile.ZipFile('$TMPZ','w',zipfile.ZIP_DEFLATED);z.write('presign_lambda.py');z.close()")
ENV="Variables={BUCKET=$BUCKET,KEY_SHA256=$KEYHASH}"
if aws lambda get-function --function-name $FN --region $REGION >/dev/null 2>&1; then
  aws lambda update-function-code --function-name $FN --region $REGION --zip-file fileb://$TMPZ >/dev/null
  aws lambda wait function-updated --function-name $FN --region $REGION
  aws lambda update-function-configuration --function-name $FN --region $REGION --environment "$ENV" --timeout 30 --memory-size 1024 >/dev/null
else
  aws lambda create-function --function-name $FN --region $REGION --runtime python3.12 --handler presign_lambda.handler \
    --role "$ROLE_ARN" --zip-file fileb://$TMPZ --timeout 30 --memory-size 1024 --environment "$ENV" --tags "$TAGS" >/dev/null
  echo "created function $FN"
fi
aws lambda wait function-updated --function-name $FN --region $REGION 2>/dev/null || aws lambda wait function-active --function-name $FN --region $REGION
aws lambda put-function-concurrency --function-name $FN --region $REGION --reserved-concurrent-executions 10 >/dev/null
if ! aws lambda get-function-url-config --function-name $FN --region $REGION >/dev/null 2>&1; then
  aws lambda create-function-url-config --function-name $FN --region $REGION --auth-type NONE >/dev/null
  aws lambda add-permission --function-name $FN --region $REGION --statement-id url-public --action lambda:InvokeFunctionUrl \
    --principal '*' --function-url-auth-type NONE >/dev/null
  aws lambda add-permission --function-name $FN --region $REGION --statement-id url-invoke --action lambda:InvokeFunction \
    --principal '*' --invoked-via-function-url >/dev/null 2>&1 || true
fi
URL=$(aws lambda get-function-url-config --function-name $FN --region $REGION --query FunctionUrl --output text)
rm -rf "$(dirname "$TMPZ")"
echo "endpoint $URL"
echo "bucket   $BUCKET"
