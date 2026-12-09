#!/usr/bin/env python3
"""Test adversarial config: context_length as max int (2147483647) against load_model_config.

Config: {"preflight":{"mode":3,"context_length":2147483647}}
Expected mode: 3
"""

import sys
import os
import json
import tempfile
from pathlib import Path

# Add scripts directory to path
SCRIPTS_DIR = Path(__file__).resolve().parent / "unified-integration" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

# Import the adaptive_preflight module
import importlib.util

module_path = SCRIPTS_DIR / "adaptive_preflight.py"
spec = importlib.util.spec_from_file_location("adaptive_preflight", module_path)
adaptive_preflight = importlib.util.module_from_spec(spec)
sys.modules["adaptive_preflight"] = adaptive_preflight
spec.loader.exec_module(adaptive_preflight)

# Import the load_model_config function and MODE_LOCAL
load_model_config = adaptive_preflight.load_model_config
ModelConfig = adaptive_preflight.ModelConfig
MODE_LOCAL = adaptive_preflight.MODE_LOCAL


def run_test():
    """Test the adversarial config with context_length as max int (2147483647)."""

    # Create a temporary directory for the test
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)

        # Set up environment variables to isolate the test
        os.environ["AGENT_ENHANCEMENTS_API_FILE"] = str(tmp_path / "ui.api.json")
        os.environ["AGENT_ENHANCEMENTS_STATE_DIR"] = str(tmp_path / 'ae-state')
        os.environ["AGENT_MEMORY_ROOT"] = str(tmp_path / "memory")
        os.environ["HOME"] = str(tmp_path / "home")
        os.environ["XDG_CONFIG_HOME"] = str(tmp_path / "home" / ".config")

        # Write the test config with context_length as max int (2147483647)
        api_file = tmp_path / "ui.api.json"
        config_doc = {
            "version": 2,
            "api_keys": {"PREFLIGHT_API_KEY": ["fixture-key"]},
            "connections": {},
            "mcp": {},
            "preflight": {
                "mode": 3,
                "context_length": 2147483647
            }
        }
        api_file.write_text(json.dumps(config_doc))

        # Call load_model_config with the config
        config = load_model_config(config_doc)

        # Check results
        actual_mode = config.mode
        diagnosis = config.diagnosis
        context_length = config.context_length

        # Expected mode is 3 (MODE_LOCAL)
        expected_mode = MODE_LOCAL  # 3

        # Determine if test passed
        # The mode should be 3, and since validation is deferred to runtime,
        # the diagnosis should be empty at config load time
        # context_length should be accepted as 2147483647 at load time
        passed = (actual_mode == expected_mode and
                  diagnosis == "" and
                  context_length == 2147483647)

        # Build result object matching expected output format
        result = {
            "test": "context_length_max_int",
            "passed": passed,
            "actualMode": actual_mode,
            "diagnosis": diagnosis,
            "details": {
                "expectedMode": expected_mode,
                "config": config_doc["preflight"],
                "context_length": context_length,
                "mode_accepted_at_load": (actual_mode == expected_mode),
                "diagnosis_empty_at_load": (diagnosis == ""),
                "context_length_accepted_at_load": (context_length == 2147483647),
                "validation_deferred_to_runtime": True
            }
        }

        return result


if __name__ == "__main__":
    result = run_test()
    print(json.dumps(result, indent=2))

    # Exit with appropriate code
    sys.exit(0 if result["passed"] else 1)