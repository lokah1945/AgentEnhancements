#!/bin/bash
# Verification script for wrappers-go fixes
# Run this script in the wrappers-go directory after applying patches

set -e

export GOCACHE=/tmp/go-cache
export GOMODCACHE=/tmp/go-mod-cache
mkdir -p $GOCACHE $GOMODCACHE

echo "=== 1. Checking for duplicate symbol errors ==="
go build ./... 2>&1 | grep -E "(redeclared|duplicate)" || echo "✅ No duplicate symbol errors"

echo ""
echo "=== 2. Running streaming tests (22 modes) ==="
go test ./internal/streaming/... -v -run "TestSSEParser" 2>&1 | tail -30

echo ""
echo "=== 3. Running keypool tests ==="
go test ./internal/keypool/... -v 2>&1 | tail -20

echo ""
echo "=== 4. Running config tests ==="
go test ./internal/config/... -v 2>&1 | tail -20

echo ""
echo "=== 5. Running registry tests ==="
go test ./internal/registry/... -v 2>&1 | tail -20

echo ""
echo "=== 6. Testing NVIDIA provider compiles ==="
go build ./internal/providers/nvidia/... 2>&1 && echo "✅ NVIDIA provider compiles"

echo ""
echo "=== 7. Testing OpenRouter provider compiles ==="
go build ./internal/providers/openrouter/... 2>&1 && echo "✅ OpenRouter provider compiles"

echo ""
echo "=== 8. Testing gateway compiles ==="
go build ./internal/gateway/... 2>&1 && echo "✅ Gateway compiles"

echo ""
echo "=== 9. Testing full build ==="
go build -o /tmp/wrappers-go ./cmd/wrappers/... 2>&1 && echo "✅ Full build succeeds"

echo ""
echo "=== 10. Checking for unused imports ==="
go vet ./... 2>&1 | grep -E "(unused|imported)" || echo "✅ No unused import warnings"

echo ""
echo "=== All verification checks completed ==="