---
title: Preflight Config Restructure Design
version: 1.0
date: 2026-12-04
status: approved
---

## Problem Statement

The current `preflight` section in `ui.api.json` mixes mode selection with mode-specific configuration fields. The user wants:

1. `preflight` section should ONLY contain `mode` (0, 1, 2, or 3)
2. Mode 2 config should be in `preflight_mode2` section
3. Mode 3 config should be in `preflight_mode3` section
4. Each mode config should have its own `deadline_ms` field
3. Config loading should merge the appropriate mode-specific config when that mode is selected

## Current Structure (Problematic)

```json
"preflight": {
  "mode": 3,
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434",
  "model": "functiongemma:270m",
  "device": "cpu",
  "context_length": 1024,
  "max_output_tokens": 32,
  "deadline_ms": 7200,
  "keep_alive": -1
}
```

## Desired Structure

```json
"preflight": {
  "mode": 3
},
"preflight_mode2": {
  "endpoint": "https://openrouter.ai/api/v1",
  "sdk": "openai",
  "model": "anthropic/claude-3.5-sonnet",
  "api_key_ref": "PREFLIGHT_API_KEY",
  "deadline_ms": 2000
},
"preflight_mode3": {
  "provider": "ollama",
  "endpoint": "http://127.0.0.1:11434",
  "model": "functiongemma:270m",
  "device": "cpu",
  "context_length": 1024,
  "max_output_tokens": 32,
  "deadline_ms": 7200,
  "keep_alive": -1
}
```

## Implementation Plan

### 1. Update JSON Schema (`ui.api.schema.json`)
- Restrict `preflight` to only allow `mode` property
- Add `preflight_mode2` and `preflight_mode3` schema definitions
- Each with their own `deadline_ms` field

### 2. Update Config Loading (`adaptive_preflight.py`)
- Modify `load_model_config()` to read from `preflight_mode2` or `preflight_mode3` based on selected mode
- Merge mode-specific config with base config
- Keep backward compatibility during transition

### 3. Update Documentation (`ADAPTIVE_PREFLIGHT.md`)
- Update configuration examples to show new structure
- Document the mode-specific config sections

### 4. Update Example Config (`ui.api.json`)
- Restructure to new format

### 5. Update Tests
- Ensure tests pass with new config structure

## Files to Modify

1. `unified-integration/config/ui.api.schema.json` - Schema validation
2. `unified-integration/scripts/adaptive_preflight.py` - Config loading logic
3. `docs/ADAPTIVE_PREFLIGHT.md` - Documentation
4. `ui.api.json` - Example configuration
5. Tests (will need updates for new structure)

## Backward Compatibility

During transition, we should:
- Accept old format (fields directly in `preflight`) but prefer new format
- Log a deprecation warning if old format is used
- New format takes precedence when both exist

## Deadline Configuration

- Mode 2 default deadline: 2000ms (2s) - configurable via `preflight_mode2.deadline_ms`
- Mode 3 default deadline: 7200ms (7.2s) - configurable via `preflight_mode3.deadline_ms`
- Mode 0/1: 2000ms (2s) - not configurable, uses default
- Environment variable `AE_PREFLIGHT_DEADLINE_MS` still overrides all

## Acceptance Criteria

1. `preflight` section only has `mode` field
2. Mode 2 config in `preflight_mode2` with its own `deadline_ms`
3. Mode 3 config in `preflight_mode3` with its own `deadline_ms`
4. All existing tests pass
5. Live verification works with new structure
6. Documentation updated