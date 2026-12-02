#!/usr/bin/env python3
"""Ollama provider for Adaptive Preflight Mode 3.

Handles detection, installation, service management, model management,
and compatibility assessment for local Ollama instances.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from adaptive_preflight import ModelConfig, PreflightError


@dataclass
class OllamaStatus:
    """Status of Ollama installation and service."""
    installed: bool = False
    version: str = ""
    running: bool = False
    endpoint: str = "http://127.0.0.1:11434"
    models: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""


@dataclass
class ModelCompatibility:
    """Compatibility assessment for a model."""
    model: str
    status: str  # compatible, limited, incompatible, not_tested, resource_warning
    details: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


@dataclass
class ProvisioningResult:
    """Result of Mode 3 provisioning."""
    success: bool
    message: str
    ollama_status: Optional[OllamaStatus] = None
    model_compatibility: Optional[ModelCompatibility] = None


DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434"
DEFAULT_MODEL = "functiongemma:270m"
DEFAULT_DEVICE = "cpu"
DEFAULT_CONTEXT_LENGTH = 1024
DEFAULT_MAX_OUTPUT_TOKENS = 256

# Models known to work well for function calling / structured output
RECOMMENDED_MODELS = [
    "functiongemma:270m",
    "functiongemma:1b",
    "gemma3:270m",
    "gemma3:1b",
    "qwen3:0.6b",
    "qwen3:1.7b",
    "qwen2.5:0.5b",
    "qwen2.5:1.5b",
    "llama3.2:1b",
    "llama3.2:3b",
]


def _valid_ollama_endpoint(endpoint: str) -> bool:
    """Validate Ollama endpoint - must be HTTP/HTTPS to localhost."""
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if not bool(parts.netloc):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.fragment:
        return False
    host = parts.hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        try:
            import ipaddress
            ip = ipaddress.ip_address(host)
            if not ip.is_loopback:
                return False
        except ValueError:
            return False
    return True


def _request_json(url: str, payload: Optional[Dict[str, Any]] = None,
                  timeout: float = 10.0) -> Any:
    """Make a JSON request to Ollama API."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    data = json.dumps(payload).encode("utf-8") if payload else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read()
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise PreflightError(f"http_{exc.code}") from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, TimeoutError) or (
                isinstance(reason, OSError) and "timed out" in str(reason)):
            raise PreflightError("timeout") from None
        raise PreflightError("network_error") from None
    except TimeoutError:
        raise PreflightError("timeout") from None
    except (ValueError, UnicodeError) as exc:
        raise PreflightError("invalid_response_json", type(exc).__name__) from None


def detect_ollama(endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> OllamaStatus:
    """Detect Ollama installation, version, and service status."""
    status = OllamaStatus(endpoint=endpoint)

    # Check if ollama binary exists
    ollama_path = shutil.which("ollama")
    if not ollama_path:
        status.error = "Ollama not found in PATH"
        return status

    status.installed = True

    # Get version
    try:
        result = subprocess.run([ollama_path, "--version"],
                                capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            status.version = result.stdout.strip()
    except Exception:
        pass

    # Check if service is running and get models
    try:
        models_data = _request_json(f"{endpoint}/api/tags")
        status.running = True
        status.models = models_data.get("models", [])
    except PreflightError as exc:
        if exc.code == "network_error" or exc.code == "timeout":
            status.error = f"Ollama service not reachable: {exc.code}"
        else:
            status.error = f"Ollama API error: {exc.code}"
    except Exception as exc:
        status.error = f"Unexpected error: {type(exc).__name__}"

    return status


def install_ollama() -> bool:
    """Install Ollama using the official install script.

    Returns True on success, False on failure.
    """
    system = platform.system().lower()

    if system == "linux":
        # Use official install script
        try:
            script = urllib.request.urlopen("https://ollama.com/install.sh", timeout=30).read()
            result = subprocess.run(["bash"], input=script, capture_output=True, timeout=120)
            return result.returncode == 0
        except Exception:
            return False
    elif system == "darwin":
        # macOS - recommend manual install or use Homebrew
        print("On macOS, please install Ollama manually from https://ollama.com/download", file=sys.stderr)
        print("Or use: brew install ollama", file=sys.stderr)
        return False
    else:
        print(f"Unsupported platform: {system}", file=sys.stderr)
        return False


def ensure_service_running(endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> bool:
    """Ensure Ollama service is running. Attempts to start if not running."""
    status = detect_ollama(endpoint)
    if status.running:
        return True

    # Try to start Ollama serve in background
    ollama_path = shutil.which("ollama")
    if not ollama_path:
        return False

    try:
        # Start ollama serve in background
        subprocess.Popen([ollama_path, "serve"],
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         start_new_session=True)
        # Wait a bit for startup
        time.sleep(2)

        # Verify it's running
        for _ in range(10):
            status = detect_ollama(endpoint)
            if status.running:
                return True
            time.sleep(0.5)
    except Exception:
        pass

    return False


def list_models(endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> List[Dict[str, Any]]:
    """List available models in Ollama."""
    try:
        data = _request_json(f"{endpoint}/api/tags")
        return data.get("models", [])
    except PreflightError:
        return []


def pull_model(model: str, endpoint: str = DEFAULT_OLLAMA_ENDPOINT,
               progress_callback: Optional[callable] = None) -> bool:
    """Pull a model from Ollama library."""
    try:
        payload = {"name": model, "stream": False}
        # Use longer timeout for model pull
        data = _request_json(f"{endpoint}/api/pull", payload, timeout=300)
        return data.get("status") == "success"
    except PreflightError as exc:
        print(f"Failed to pull model {model}: {exc}", file=sys.stderr)
        return False


def remove_model(model: str, endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> bool:
    """Remove a model from Ollama."""
    try:
        payload = {"name": model}
        data = _request_json(f"{endpoint}/api/delete", payload)
        return data.get("status") == "success"
    except PreflightError:
        return False


def inspect_model(model: str, endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> Dict[str, Any]:
    """Get detailed information about a model."""
    try:
        payload = {"name": model}
        return _request_json(f"{endpoint}/api/show", payload)
    except PreflightError:
        return {}


def assess_model_compatibility(model: str, endpoint: str = DEFAULT_OLLAMA_ENDPOINT,
                               config: Optional[ModelConfig] = None) -> ModelCompatibility:
    """Assess model compatibility for Mode 3 use cases."""
    compat = ModelCompatibility(model=model, status="not_tested")

    # Check if model exists locally
    models = list_models(endpoint)
    model_info = next((m for m in models if m.get("name") == model), None)

    if not model_info:
        compat.status = "incompatible"
        compat.details["error"] = "Model not found locally"
        return compat

    compat.details["size"] = model_info.get("size", 0)
    compat.details["digest"] = model_info.get("digest", "")
    compat.details["details"] = model_info.get("details", {})

    # Estimate RAM requirements (rough: model size * 1.5 for KV cache + overhead)
    size_bytes = model_info.get("size", 0)
    size_gb = size_bytes / (1024 ** 3)
    estimated_ram_gb = size_gb * 1.5 + 0.5  # Base overhead

    compat.details["estimated_ram_gb"] = round(estimated_ram_gb, 2)

    if estimated_ram_gb > 8:
        compat.warnings.append(f"Model may require ~{estimated_ram_gb:.1f}GB RAM (exceeds 8GB)")
        compat.status = "resource_warning"
    elif estimated_ram_gb > 4:
        compat.warnings.append(f"Model may require ~{estimated_ram_gb:.1f}GB RAM (exceeds 4GB)")
        if compat.status == "not_tested":
            compat.status = "resource_warning"
    elif estimated_ram_gb > 1:
        compat.warnings.append(f"Model may require ~{estimated_ram_gb:.1f}GB RAM")

    # Test basic chat completion
    try:
        test_payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Hello"}],
            "stream": False,
            "options": {"num_predict": 10}
        }
        response = _request_json(f"{endpoint}/api/chat", test_payload, timeout=30)
        if response.get("message", {}).get("content"):
            compat.details["chat_completion"] = True
        else:
            compat.details["chat_completion"] = False
            compat.status = "incompatible"
            compat.details["error"] = "Chat completion failed"
    except PreflightError as exc:
        compat.details["chat_completion"] = False
        compat.status = "incompatible"
        compat.details["error"] = f"Chat completion error: {exc.code}"

    # Test structured output (JSON format)
    try:
        test_payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "Output JSON only: {\"test\": \"value\"}"},
                {"role": "user", "content": "Test"}
            ],
            "stream": False,
            "format": "json",
            "options": {"num_predict": 50}
        }
        response = _request_json(f"{endpoint}/api/chat", test_payload, timeout=30)
        content = response.get("message", {}).get("content", "")
        try:
            json.loads(content)
            compat.details["structured_output"] = True
        except (json.JSONDecodeError, ValueError):
            compat.details["structured_output"] = False
    except PreflightError:
        compat.details["structured_output"] = False

    # Test tool calling capability (if model supports it)
    # This is a simple check - real tool calling needs more complex testing
    compat.details["tool_calling"] = "unknown"

    # Determine overall status
    if compat.status == "not_tested":
        if compat.details.get("chat_completion") and compat.details.get("structured_output"):
            compat.status = "compatible"
        elif compat.details.get("chat_completion"):
            compat.status = "limited"
        else:
            compat.status = "incompatible"

    return compat


def check_resources(model: str, endpoint: str = DEFAULT_OLLAMA_ENDPOINT) -> Dict[str, Any]:
    """Check system resources for running a model."""
    import psutil

    models = list_models(endpoint)
    model_info = next((m for m in models if m.get("name") == model), None)

    if not model_info:
        return {"error": "Model not found"}

    size_bytes = model_info.get("size", 0)
    size_gb = size_bytes / (1024 ** 3)
    estimated_ram_gb = size_gb * 1.5 + 0.5

    mem = psutil.virtual_memory()
    available_gb = mem.available / (1024 ** 3)
    total_gb = mem.total / (1024 ** 3)

    disk = psutil.disk_usage("/")
    available_disk_gb = disk.free / (1024 ** 3)

    return {
        "model_size_gb": round(size_gb, 2),
        "estimated_ram_gb": round(estimated_ram_gb, 2),
        "available_ram_gb": round(available_gb, 2),
        "total_ram_gb": round(total_gb, 2),
        "available_disk_gb": round(available_disk_gb, 2),
        "ram_sufficient": available_gb >= estimated_ram_gb,
        "disk_sufficient": available_disk_gb >= size_gb * 2,  # Need space for model + temp
    }


def provision_mode3(config: ModelConfig) -> ProvisioningResult:
    """Full provisioning for Mode 3: detect/install Ollama, pull model, verify."""
    endpoint = config.endpoint or DEFAULT_OLLAMA_ENDPOINT
    model = config.model or DEFAULT_MODEL

    # Step 1: Detect Ollama
    status = detect_ollama(endpoint)
    if not status.installed:
        # Try to install
        print("Ollama not found. Attempting installation...", file=sys.stderr)
        if not install_ollama():
            return ProvisioningResult(
                success=False,
                message="Failed to install Ollama",
                ollama_status=status
            )
        status = detect_ollama(endpoint)

    # Step 2: Ensure service running
    if not status.running:
        print("Starting Ollama service...", file=sys.stderr)
        if not ensure_service_running(endpoint):
            return ProvisioningResult(
                success=False,
                message="Failed to start Ollama service",
                ollama_status=status
            )
        status = detect_ollama(endpoint)

    # Step 3: Check/pull model
    models = list_models(endpoint)
    model_exists = any(m.get("name") == model for m in models)

    if not model_exists:
        print(f"Pulling model {model}...", file=sys.stderr)
        if not pull_model(model, endpoint):
            return ProvisioningResult(
                success=False,
                message=f"Failed to pull model {model}",
                ollama_status=status
            )

    # Step 4: Assess compatibility
    compat = assess_model_compatibility(model, endpoint, config)

    if compat.status == "incompatible":
        return ProvisioningResult(
            success=False,
            message=f"Model {model} is incompatible: {compat.details.get('error', 'unknown')}",
            ollama_status=status,
            model_compatibility=compat
        )

    # Step 5: Check resources
    resources = check_resources(model, endpoint)
    if not resources.get("ram_sufficient", True):
        compat.warnings.append(f"Insufficient RAM: need ~{resources['estimated_ram_gb']}GB, have {resources['available_ram_gb']}GB")
        if compat.status != "resource_warning":
            compat.status = "resource_warning"

    return ProvisioningResult(
        success=True,
        message=f"Mode 3 provisioned successfully with model {model}",
        ollama_status=status,
        model_compatibility=compat
    )


def call_ollama_chat(endpoint: str, model: str, messages: List[Dict[str, str]],
                     options: Optional[Dict[str, Any]] = None,
                     format_json: bool = False,
                     timeout: float = 30.0) -> Dict[str, Any]:
    """Call Ollama chat API directly."""
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if options:
        payload["options"] = options
    if format_json:
        payload["format"] = "json"

    return _request_json(f"{endpoint}/api/chat", payload, timeout)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Ollama provider for AE Mode 3")
    parser.add_argument("--detect", action="store_true", help="Detect Ollama status")
    parser.add_argument("--install", action="store_true", help="Install Ollama")
    parser.add_argument("--pull", type=str, help="Pull a model")
    parser.add_argument("--list", action="store_true", help="List models")
    parser.add_argument("--assess", type=str, help="Assess model compatibility")
    parser.add_argument("--provision", action="store_true", help="Full Mode 3 provisioning")
    parser.add_argument("--endpoint", type=str, default=DEFAULT_OLLAMA_ENDPOINT, help="Ollama endpoint")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL, help="Model name")
    parser.add_argument("--config", type=str, help="Path to ModelConfig JSON")

    args = parser.parse_args()

    if args.config:
        with open(args.config) as f:
            config_data = json.load(f)
        config = ModelConfig(**config_data)
    else:
        config = ModelConfig(
            mode=3,
            endpoint=args.endpoint,
            model=args.model,
            device="cpu",
            context_length=1024,
            max_output_tokens=256
        )

    if args.detect:
        status = detect_ollama(args.endpoint)
        print(json.dumps(status.__dict__, indent=2))
    elif args.install:
        success = install_ollama()
        print(f"Installation: {'success' if success else 'failed'}")
    elif args.pull:
        success = pull_model(args.pull, args.endpoint)
        print(f"Pull: {'success' if success else 'failed'}")
    elif args.list:
        models = list_models(args.endpoint)
        print(json.dumps(models, indent=2))
    elif args.assess:
        compat = assess_model_compatibility(args.assess, args.endpoint)
        print(json.dumps(compat.__dict__, indent=2))
    elif args.provision:
        result = provision_mode3(config)
        print(json.dumps(result.__dict__, indent=2))
    else:
        parser.print_help()