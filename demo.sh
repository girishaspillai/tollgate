#!/usr/bin/env bash
# End-to-end walkthrough against a running Tollgate (default: the offline fake provider).
#   TOLLGATE_ADMIN_KEY=dev uvicorn tollgate.app:create_app --factory &
#   ./demo.sh
set -euo pipefail
BASE=${BASE:-http://127.0.0.1:8000}
ADMIN=${TOLLGATE_ADMIN_KEY:-dev}
MODEL=${MODEL:-fake-model}
j() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

say "1. Create a tenant with a \$5/month budget"
KEY=$(curl -sf -X POST "$BASE/admin/tenants" -H "x-admin-key: $ADMIN" -H 'content-type: application/json' \
  -d '{"id":"acme-insurance","monthly_budget_usd":5}' | j "['api_key']")
echo "api key: ${KEY:0:10}..."

say "2. Register two versions of a prompt"
curl -sf -X POST "$BASE/admin/prompts/extract-policy/versions" -H "x-admin-key: $ADMIN" -H 'content-type: application/json' \
  -d "{\"model\":\"$MODEL\",\"template\":\"You are an expert insurance analyst. Read the following policy text very carefully and extract the insured name, the policy number and the total insured value. Be thorough and explain your reasoning before answering. Policy text: \$text\"}"; echo
curl -sf -X POST "$BASE/admin/prompts/extract-policy/versions" -H "x-admin-key: $ADMIN" -H 'content-type: application/json' \
  -d "{\"model\":\"$MODEL\",\"template\":\"Extract insured_name, policy_no, tiv as JSON from: \$text\"}"; echo

TEXT='Policy AX-2291 issued to Northwind Traders Ltd. Total insured value GBP 4,200,000.'
call() { curl -sf -X POST "$BASE/v1/complete" -H "x-api-key: $KEY" -H 'content-type: application/json' -d "$1"; }

say "3. Call v1"
CALL=$(call "{\"prompt\":\"extract-policy\",\"version\":1,\"variables\":{\"text\":\"$TEXT\"}}")
echo "$CALL" | python3 -m json.tool
ID=$(echo "$CALL" | j "['id']")

say "4. Same call again -> served from cache, costs \$0"
call "{\"prompt\":\"extract-policy\",\"version\":1,\"variables\":{\"text\":\"$TEXT\"}}" \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print({k:d[k] for k in ('cached','cost_usd')})"

say "5. Replay that exact call against v2 and compare"
curl -sf -X POST "$BASE/v1/calls/$ID/replay" -H "x-api-key: $KEY" -H 'content-type: application/json' -d '{"version":2}' \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print(json.dumps({'delta':d['delta']}, indent=2))"

say "6. Ledger"
curl -sf "$BASE/v1/ledger" -H "x-api-key: $KEY" | python3 -m json.tool
