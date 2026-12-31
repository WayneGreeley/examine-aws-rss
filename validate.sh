#!/bin/bash
# Local pre-deployment validation for the AWS News Learning Agent.

set -u

AWS_PROFILE="${AWS_PROFILE:-default}"
AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_PROFILE AWS_REGION

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m'

pass_count=0
fail_count=0

check_pass() {
    echo -e "${GREEN}✓${NC} $1"
    ((pass_count += 1))
}

check_fail() {
    echo -e "${RED}✗${NC} $1"
    ((fail_count += 1))
}

check_warn() {
    echo -e "${YELLOW}⚠${NC} $1"
}

echo "AWS News Learning Agent - Pre-Deployment Validation"
echo "===================================================="

echo ""
echo "1. Checking required tools..."
if command -v sam &> /dev/null; then
    check_pass "SAM CLI is installed ($(sam --version))"
else
    check_fail "SAM CLI is not installed"
fi

if command -v aws &> /dev/null; then
    check_pass "AWS CLI is installed"
    if aws sts get-caller-identity \
        --profile "$AWS_PROFILE" \
        --region "$AWS_REGION" &> /dev/null; then
        check_pass "AWS credentials are valid for profile $AWS_PROFILE"
    else
        check_fail "AWS credentials are not configured for profile $AWS_PROFILE; run aws login --profile $AWS_PROFILE"
    fi
else
    check_fail "AWS CLI is not installed"
fi

if command -v python3 &> /dev/null; then
    check_pass "Python is installed ($(python3 --version))"
else
    check_fail "Python 3 is not installed"
fi

echo ""
echo "2. Checking required files..."
required_files=(
    "template.yaml"
    "secret-template.yaml"
    "README.md"
    "SECURITY.md"
    "DEPLOYMENT.md"
    "QUICKSTART.md"
    "LICENSE"
    ".gitignore"
    "samconfig.toml.example"
    "src/fetch_rss/app.py"
    "src/fetch_rss/requirements.txt"
    "src/record_feedback/app.py"
    "src/record_feedback/requirements.txt"
    "tests/test_fetch_rss.py"
    "tests/test_record_feedback.py"
)

for file in "${required_files[@]}"; do
    if [ -f "$file" ]; then
        check_pass "Found: $file"
    else
        check_fail "Missing: $file"
    fi
done

echo ""
echo "3. Checking for sensitive files..."
for file in samconfig.toml .env .env.local; do
    if [ -f "$file" ]; then
        check_warn "Found local sensitive file: $file (ensure it remains gitignored)"
    else
        check_pass "No local sensitive file: $file"
    fi
done

echo ""
echo "4. Scanning source for obvious credentials..."
if grep -RInE 'AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|BEGIN (RSA|OPENSSH|EC|DSA) PRIVATE KEY' src/ tests/; then
    check_fail "Possible credential material found in source"
else
    check_pass "No obvious access keys or private keys in source"
fi

echo ""
echo "5. Validating both CloudFormation templates..."
if sam validate --lint --template template.yaml &> /dev/null; then
    check_pass "Application template is valid"
else
    check_fail "Application template validation failed"
fi

if sam validate --lint --template secret-template.yaml &> /dev/null; then
    check_pass "Secret template is valid"
else
    check_fail "Secret template validation failed"
fi

echo ""
echo "6. Running unit tests with built Lambda dependencies..."
if [ -d ".aws-sam/build/FetchRssFunction" ] && [ -d ".aws-sam/build/RecordFeedbackFunction" ]; then
    if AWS_EC2_METADATA_DISABLED=true \
        PYTHONPATH=".aws-sam/build/FetchRssFunction:.aws-sam/build/RecordFeedbackFunction" \
        python3 -m unittest discover -s tests -v; then
        check_pass "Unit tests passed"
    else
        check_fail "Unit tests failed"
    fi
else
    check_warn "Build artifacts not found; run sam build before running unit tests"
fi

echo ""
echo "===================================================="
echo -e "Summary: ${GREEN}${pass_count} passed${NC}, ${RED}${fail_count} failed${NC}"

if [ "$fail_count" -eq 0 ]; then
    echo -e "${GREEN}All required checks passed.${NC}"
    exit 0
fi

echo -e "${RED}Fix the failed checks before deploying.${NC}"
exit 1
