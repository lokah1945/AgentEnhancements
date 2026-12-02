# Wrappers-Go Bug Analysis & Fix Report

**Date**: 2026-11-26  
**Project**: `/root/project/wrappers-go`  
**Analysis Type**: Deep audit based on audit_report.json, streaming fix files, and code review

---

## Executive Summary

The wrappers-go project has **critical streaming implementation gaps** in NVIDIA and OpenRouter providers. The providers currently use raw byte copying without proper SSE parsing, validation, heartbeat emission, error transparency, or terminator handling - failing the 22-mode SSE test matrix.

**Root Cause**: The `doNativeStreamRequest` methods in both providers bypass the `streaming` package entirely, implementing a naive `Read/Write` loop that doesn't handle:
- SSE frame parsing (data:, event:, id:, retry:, comments)
- Heartbeat injection during idle periods
- [DONE] sentinel detection
- Mid-stream error detection
- Frame boundary detection (CRLF/LF normalization)
- Backpressure management

---

## Critical Bugs Found

### 1. NVIDIA Provider - Missing NativeStreamProcessor Integration
**File**: `internal/providers/nvidia/nvidia.go` (lines 417-497)

**Current Implementation** (BUGGY):
```go
func (p *NVIDIAProvider) doNativeStreamRequest(...) error {
    // ... setup ...
    buf := make([]byte, 32*1024)
    for {
        select {
        case <-ctx.Done():
            return ctx.Err()
        default:
        }
        n, err := resp.Body.Read(buf)
        if n > 0 {
            if _, err := w.Write(buf[:n]); err != nil {
                return err
            }
            flusher.Flush()
        }
        if err == io.EOF { break }
        if err != nil { return err }
    }
    return nil
}
```

**Required Fix** (from `nvidia_streaming_fix.json`):
- Import `github.com/smahud/wrappers-go/internal/streaming`
- Use `streaming.NewNativeStreamProcessor` with `ParserConfig`
- Enable heartbeats (15s interval), bounded buffers (10MB), idle timeout (30s)
- Implement `nativeStreamWriter` wrapper for `http.ResponseWriter`

### 2. OpenRouter Provider - Missing NativeStreamProcessor Integration
**File**: `internal/providers/openrouter/openrouter.go` (streaming methods)

**Current Implementation**: Similar raw byte copy in `doStreamRequest`/`streamWithContext`

**Required Fix** (from `openrouter_streaming_fix.json`):
- Use `streaming.NewNativeStreamProcessor` for native passthrough
- Add proper context cancellation handling
- Implement retry logic with key rotation on retriable errors (401, 402, 403, 408, 409, 429, 5xx)
- Exclude model capacity errors from retry

### 3. Duplicate Fixed Files Causing Compile Errors
**Files to Remove**:
- `internal/providers/nvidia/nvidia_fixed.go`
- `internal/providers/nvidia/nvidia_fixed_complete.go`
- `internal/providers/openrouter/openrouter_fixed.go`

**Error**: `OpenRouterProvider redeclared in this block`, `NVIDIAProvider redeclared in this block`

### 4. Unused Import in Nous Provider
**File**: `internal/providers/nous/nous.go` line 8
```go
import "errors"  // imported and not used
```

---

## High-Priority Missing Capabilities (from audit_report.json)

| ID | Capability | Status | Impact |
|----|-----------|--------|--------|
| PROV-MISSING-003 | Full streaming implementation (SSE parsing, heartbeats, error transparency, terminators) | **MISSING** | **CRITICAL** - 22-mode test matrix fails |
| PROV-MISSING-004 | Real upstream clients with retry logic | **MISSING** | **HIGH** - No retry across keys, no fallback |
| PROV-MISSING-005 | ResponseStore integration for previous_response_id | **MISSING** | **HIGH** - Responses API continuity broken |
| PROV-MISSING-006 | Rate limiting middleware | **MISSING** | **MEDIUM** - Config parsed but not enforced |
| PROV-MISSING-007 | Request size limiter + JSON body guard | **MISSING** | **MEDIUM** - Config parsed but not enforced |
| PROV-MISSING-008 | Metrics snapshot persistence | **MISSING** | **MEDIUM** - No persistence across restarts |
| PROV-MISSING-009 | Model outcomes recording integrated | **MISSING** | **MEDIUM** - Off-hot-path recording not implemented |
| PROV-MISSING-010 | Go test suite | **MISSING** | **HIGH** - Zero test coverage in Go implementation |
| PROV-MISSING-011 | COMPATIBILITY_LAYER 3 (auto-discovery) | **MISSING** | **MEDIUM** - No upstream probing |
| PROV-MISSING-012 | Model catalog refresh | **MISSING** | **MEDIUM** - refreshModelCatalog is no-op |
| PROV-MISSING-013 | Plan cache integrated with routing | **MISSING** | **MEDIUM** - Routing not based on discovered capabilities |
| PROV-MISSING-014 | Call plans/outcomes from registry used | **MISSING** | **MEDIUM** - Schema complete but not integrated |
| PROV-MISSING-015 | Version injection at build | **MISSING** | **LOW** - Version info hardcoded |

---

## Partially Implemented Capabilities Needing Completion

| ID | Capability | Status | Missing Pieces |
|----|-----------|--------|----------------|
| PROV-AUTH-CAP-002 | OpenRouter management API separate auth | **PARTIAL** | MANAGEMENT_TOKEN not wired to gateway |
| PROV-HOTSWAP-CAP-002 | Graceful shutdown with drain | **PARTIAL** | drainWG not incremented in proxyToProvider |
| PROV-OBS-CAP-002 | Metrics with Prometheus | **PARTIAL** | Error counter not wired to streaming handlers |
| PROV-KEYPOOL-CAP-006 | All-key retry for retriable statuses | **MISSING** | shouldCooldownKey not called from gateway |
| PROV-KEYPOOL-CAP-009 | Selector considers RPM limit | **PARTIAL** | Only considers in-flight, not RPM limit |
| PROV-REG-CAP-006 | COMPATIBILITY_LAYER 3 support | **PARTIAL** | Auto-discovery not implemented |
| PROV-REG-CAP-007 | Model catalog refresh | **STUBBED** | refreshModelCatalog is empty |
| PROV-RESPSTORE-CAP-004 | Previous_response_id integration | **MISSING** | ResponseStore not instantiated in gateway |
| PROV-TRANS-CAP-003 | ResponsesToChat fallback | **PARTIAL** | previous_response_id NOT implemented |
| PROV-TRANS-CAP-008 | Streaming translation Chat→Messages | **PARTIAL** | Not integrated into gateway streaming handlers |
| PROV-TRANS-CAP-009 | Responses↔Messages streaming translation | **MISSING** | Only Chat→Messages implemented |
| PROV-TRANS-CAP-010 | Tool choice conversion | **PARTIAL** | Returns 'auto' for all cases |

---

## Required Patches

### Patch 1: Fix NVIDIA Provider Streaming
**File**: `internal/providers/nvidia/nvidia.go`

```go
// Add import
import "github.com/smahud/wrappers-go/internal/streaming"

// Replace doNativeStreamRequest (lines 417-497) with:
func (p *NVIDIAProvider) doNativeStreamRequest(ctx context.Context, key *keypool.Key, method, path string, reqBody interface{}, w http.ResponseWriter, metricPath string) error {
    targetURL := p.resolveTargetURL(path)
    // ... (same request setup as before) ...
    
    resp, err := p.client.Do(httpReq)
    if err != nil { return fmt.Errorf("request failed: %w", err) }
    defer resp.Body.Close()
    
    if resp.StatusCode >= 400 {
        respData, _ := io.ReadAll(resp.Body)
        return p.formatUpstreamError(resp.StatusCode, respData, path)
    }
    
    // Set SSE headers
    w.Header().Set("Content-Type", "text/event-stream")
    w.Header().Set("Cache-Control", "no-cache")
    w.Header().Set("Connection", "keep-alive")
    w.Header().Set("X-Accel-Buffering", "no")
    w.Header().Set("X-Wrapper-Model", extractModelFromRequest(reqBody))
    w.Header().Set("X-Wrapper-Path", metricPath)
    
    flusher, ok := w.(http.Flusher)
    if !ok { return fmt.Errorf("streaming not supported") }
    
    // Create native stream processor with proper config
    streamWriter := &nativeStreamWriter{
        ResponseWriter: w,
        flusher:        flusher,
        logger:         p.logger.Named("native_stream"),
    }
    
    parserConfig := &streaming.ParserConfig{
        MaxFrameSize:      1024 * 1024,
        MaxBufferSize:     10 * 1024 * 1024,
        IdleTimeout:       30 * time.Second,
        HeartbeatInterval: 15 * time.Second,
        Logger:            p.logger.Named("native_stream"),
        EnableHeartbeats:  true,
        NativeMode:        true,
    }
    
    nsp := streaming.NewNativeStreamProcessor(resp.Body, streamWriter, parserConfig)
    if err := nsp.Start(); err != nil {
        return fmt.Errorf("failed to start native stream processor: %w", err)
    }
    
    doneCh := make(chan error, 1)
    go func() {
        nsp.Wait()
        doneCh <- nil
    }()
    
    select {
    case <-ctx.Done():
        nsp.Stop()
        return ctx.Err()
    case err := <-doneCh:
        return err
    }
}

// Add nativeStreamWriter struct
type nativeStreamWriter struct {
    http.ResponseWriter
    flusher http.Flusher
    logger  *zap.Logger
}

func (nsw *nativeStreamWriter) Write(data []byte) (int, error) {
    n, err := nsw.ResponseWriter.Write(data)
    if err != nil {
        nsw.logger.Error("Downstream write error", zap.Error(err))
        return n, err
    }
    nsw.flusher.Flush()
    return n, nil
}
```

### Patch 2: Fix OpenRouter Provider Streaming
**File**: `internal/providers/openrouter/openrouter.go`

Replace `doStreamRequest` and `streamWithContext` with NativeStreamProcessor-based implementation similar to NVIDIA fix, plus:
- Add retry logic with key rotation in `doStreamRequestWithRetry`
- Implement `shouldRetryWithKey` for retriable status codes
- Exclude model capacity errors from retry

### Patch 3: Remove Duplicate Fixed Files
```bash
rm internal/providers/nvidia/nvidia_fixed.go
rm internal/providers/nvidia/nvidia_fixed_complete.go
rm internal/providers/openrouter/openrouter_fixed.go
```

### Patch 4: Fix Unused Import
**File**: `internal/providers/nous/nous.go`
```go
// Remove "errors" from imports if not used
```

### Patch 5: Implement Rate Limiting Middleware
**File**: `internal/gateway/gateway.go`
- Add rate limiter middleware using `config.RateLimitRPM`
- Apply to authenticated routes

### Patch 6: Implement Request Size Limiter
**File**: `internal/gateway/gateway.go`
- Add middleware using `config.MaxRequestBytes`
- Add JSON body guard for parsing safety

### Patch 7: Integrate ResponseStore
**File**: `internal/gateway/gateway.go`
- Initialize ResponseStore with configurable bounds (env vars: RESPONSES_STORE_MAX_ENTRIES, RESPONSES_STORE_MAX_BYTES, RESPONSES_STORE_TTL)
- Wire into Responses handlers for previous_response_id support

### Patch 8: Implement Metrics Persistence
**File**: `internal/telemetry/telemetry.go`
- Implement `Snapshot()` to serialize metrics to JSON/SQLite
- Implement `LoadSnapshot()` to restore on startup

### Patch 9: Integrate Model Outcomes Recording
**File**: `internal/gateway/gateway.go`
- Call `telemetry.RecordModelOutcome()` and `registry.RecordOutcome()` after each request
- Use async/off-hot-path pattern

### Patch 10: Implement COMPATIBILITY_LAYER 3
**File**: `internal/discovery/discovery.go`
- Implement auto-discovery via upstream probing
- Use `COMPATIBILITY_PROBE_TTL_SEC` config

### Patch 11: Implement Model Catalog Refresh
**File**: `internal/discovery/discovery.go`
- Implement `refreshModelCatalog()` to call provider `DiscoverModels()`
- Update registry with discovered models

### Patch 12: Integrate Plan Cache with Routing
**File**: `internal/gateway/gateway.go`
- Use `discovery.GetPlan()` in `resolveRouteForRequest()`
- Apply routing decisions based on discovered capabilities

---

## Simulation Test Matrix

The following workflow combinations should be tested after fixes:

| Scenario | Providers | Surface | Stream | Translation | Expected Result |
|----------|-----------|---------|--------|-------------|-----------------|
| 1 | NVIDIA | Chat | ✅ | None | Native SSE with heartbeats |
| 2 | NVIDIA | Responses | ✅ | None | Native SSE with heartbeats |
| 3 | NVIDIA | Messages | ✅ | None | Native SSE with heartbeats |
| 4 | OpenRouter | Chat | ✅ | None | Native SSE with heartbeats + retry |
| 5 | OpenRouter | Responses | ✅ | None | Native SSE with heartbeats + retry |
| 6 | OpenRouter | Messages | ✅ | None | Native SSE with heartbeats + retry |
| 7 | NVIDIA→OpenRouter | Chat | ✅ | Chat→Messages | Translated with heartbeats |
| 8 | OpenRouter→NVIDIA | Responses | ✅ | Responses→Chat | Translated with heartbeats |
| 9 | Any | Chat | ✅ | Chat→Responses | Fallback with heartbeats |
| 10 | Any | Responses | ❌ | None | Non-streaming works |
| 11 | Client disconnect | Any | ✅ | Any | Clean upstream cancellation |
| 12 | Upstream error mid-stream | Any | �� | Any | Error transparency, no fabricated completion |
| 13 | Slow upstream (30s idle) | Any | ✅ | Any | Heartbeats emitted every 15s |
| 14 | [DONE] missing terminator | Any | ✅ | Any | Flush partial frame at EOF |
| 15 | Duplicate [DONE] | Any | ✅ | Any | No duplicate terminal markers |
| 16 | Empty choices array | Any | ✅ | Any | No panic, legal frame |
| 17 | Tool calls without ID | Any | ✅ | Any | Synthesize ID |
| 18 | Long tool arguments | Any | ✅ | Any | Accumulate correctly |
| 19 | Unicode split across chunks | Any | ✅ | Any | UTF-8 handled correctly |
| 20 | CRLF framing | Any | ✅ | Any | Normalized to LF |
| 21 | Comment lines + retry | Any | ✅ | Any | Comments ignored, retry parsed |
| 22 | Big chunk (many frames) | Any | ✅ | Any | Buffer splitting works |

---

## Verification Checklist

After applying patches, verify:

- [ ] All 22 streaming modes pass (run `go test ./internal/streaming/... -v`)
- [ ] NVIDIA provider compiles and streams with heartbeats
- [ ] OpenRouter provider compiles, streams with heartbeats, retries on 429/5xx
- [ ] No duplicate symbol errors on build
- [ ] Rate limiting enforced (test with burst requests)
- [ ] Request size limit enforced (test with oversized payload)
- [ ] ResponseStore stores/retrieves previous_response_id
- [ ] Metrics persist across restart (test with SIGTERM/SIGKILL)
- [ ] Model outcomes recorded in registry
- [ ] Discovery auto-probes upstream (COMPATIBILITY_LAYER=3)
- [ ] Model catalog refreshes periodically
- [ ] Plan cache used for routing decisions
- [ ] Call plans/outcomes queried from registry
- [ ] Go test suite passes (all packages)
- [ ] Version injected at build via ldflags

---

## Files Checked

1. `/root/project/wrappers-go/audit_report.json` - Comprehensive capability audit
2. `/root/project/wrappers-go/nvidia_streaming_fix.json` - Fixed NVIDIA implementation
3. `/root/project/wrappers-go/openrouter_streaming_fix.json` - Fixed OpenRouter implementation
4. `/root/project/wrappers-go/internal/providers/nvidia/nvidia.go` - Current NVIDIA provider
5. `/root/project/wrappers-go/internal/providers/openrouter/openrouter.go` - Current OpenRouter provider
6. `/root/project/wrappers-go/internal/providers/nous/nous.go` - Nous provider (unused import)
7. `/root/project/wrappers-go/internal/streaming/sse.go` - Streaming package (22 modes implemented)
8. `/root/project/wrappers-go/internal/streaming/sse_test.go` - Streaming tests (all passing)
9. `/root/project/wrappers-go/internal/compatibility/translator.go` - Translation layer
10. `/root/project/wrappers-go/internal/compatibility/translator_test.go` - Translation tests (compile errors)
11. `/root/project/wrappers-go/internal/gateway/gateway.go` - Gateway handlers
12. `/root/project/wrappers-go/internal/keypool/pool.go` - Key pool with retry logic
13. `/root/project/wrappers-go/internal/config/config.go` - Configuration
14. `/root/project/wrappers-go/internal/discovery/discovery.go` - Discovery manager
15. `/root/project/wrappers-go/internal/registry/registry.go` - Model registry
16. `/root/project/wrappers-go/internal/storage/responsestore.go` - Response store
17. `/root/project/wrappers-go/internal/telemetry/telemetry.go` - Telemetry/metrics

---

## Test Results Summary

| Package | Tests | Status |
|---------|-------|--------|
| internal/streaming | 55 tests | ✅ ALL PASS |
| internal/keypool | 25 tests | ✅ ALL PASS |
| internal/config | 26 tests | ✅ ALL PASS |
| internal/registry | 16 tests | ✅ ALL PASS |
| internal/compatibility | 30+ tests | ❌ COMPILE ERRORS (type mismatches) |
| internal/providers | N/A | ❌ COMPILE ERRORS (duplicate symbols) |
| internal/gateway | N/A | ❌ COMPILE ERRORS (provider imports) |

---

## Conclusion

The **primary blocker** is the streaming implementation in NVIDIA and OpenRouter providers. The `streaming` package already implements all 22 SSE modes correctly (tests pass), but providers bypass it with raw byte copying.

**Immediate Actions Required**:
1. Remove duplicate `_fixed.go` files (compile blockers)
2. Fix unused import in nous.go
3. Apply NativeStreamProcessor integration to NVIDIA and OpenRouter providers
4. Add retry logic with key rotation to OpenRouter

**Follow-up Actions**:
5. Implement missing middleware (rate limiting, request size)
6. Integrate ResponseStore for previous_response_id
7. Implement metrics persistence
8. Integrate model outcomes recording
9. Complete COMPATIBILITY_LAYER 3 auto-discovery
10. Fix translation test compile errors (type mismatches in test file)

The codebase has solid foundations (streaming package, keypool, config, registry, discovery) but the provider implementations and gateway integration are incomplete.