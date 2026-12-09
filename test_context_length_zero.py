#!/usr/bin/env python3
"""Test load_model_config with adversarial config: context_length=0 in Mode 3."""

import json
import sys
import tempfile
from pathlib import Path

# Add the scripts directory to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import adaptive_preflight as preflight


def test_context_length_zero():
    """Test load_model_config with mode=3 and context_length=0."""

    # Create a temporary directory for the test
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        api_file = tmpdir / "ui.api.json"

        # Write the adversarial config
        config = {
            "version": 2,
            "api_keys": {"PREFLIGHT_API_KEY": ["test-key"]},
            "connections": {},
            "mcp": {},
            "preflight": {
                "mode": 3,
                "context_length": 0
            }
        }
        api_file.write_text(json.dumps(config))

        # Set environment variables to point to our test config
        import os
        old_env = {}
        for key in ["AGENT_ENHANCEMENTS_API_FILE", "AGENT_ENHANCEMENTS_STATE_DIR", "AGENT_MEMORY_ROOT", "HOME", "XDG_CONFIG_HOME"]:
            old_env[key] = os.environ.get(key)
            os.environ[key] = str(tmpdir / key.lower().replace("_", "-") if key != "AGENT_ENHANCEMENTS_API_FILE" else api_file)

        try:
            # Reload the module to pick up new config path
            import importlib
            importlib.reload(preflight)

            # Call load_model_config with the adversarial config
            # Since we set up the environment, load_model_config() will read from the file
            # But we can also pass the config directly as per the function signature
            result = preflight.load_model_config(config)

            # Check the resulting mode matches expected (3)
            actual_mode = result.mode
            diagnosis = result.diagnosis

            # Prepare result
            test_result = {
                "test": "context_length_as_zero",
                "passed": actual_mode == 3,
                "actualMode": actual_mode,
                "diagnosis": diagnosis,
                "details": {
                    "endpoint": result.endpoint,
                    "model": result.model,
                    "provider": result.provider,
                    "device": result.device,
                    "context_length": result.context_length,
                    "max_output_tokens": result.max_output_tokens,
                    "requested_mode": result.requested_mode
                }
            }

            return test_result

        finally:
            # Restore environment
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


if __name__ == "__main__":
    result = test_context_length_zero()
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)
