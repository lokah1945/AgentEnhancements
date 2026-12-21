#!/usr/bin/env python3
"""Canonical checkout-local storage and subprocess environment for AE."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]


def _env_path(name: str, default, absolute: bool = True) -> Path:
    """Resolve an env-provided path: empty counts as unset, relative is refused
    so state never lands in whatever directory the agent happened to start in.
    absolute=False leaves a relative value for its consumer to reject (the
    task observer does, and degrades gracefully)."""
    path = Path(os.environ.get(name) or default).expanduser()
    if absolute and not path.is_absolute():
        raise ValueError(f'{name} must be absolute')
    return path


def state_root() -> Path:
    """Use this checkout, with an explicit override for isolated fixtures."""
    path = Path(os.environ.get('AGENT_ENHANCEMENTS_STATE_DIR') or ROOT / '.agentenhancements').expanduser()
    if not path.is_absolute():
        raise ValueError('AE state directory must be absolute')
    return path


def memory_root() -> Path:
    """Keep explicit memory overrides compatible with isolated installations."""
    return _env_path('AGENT_MEMORY_ROOT', state_root() / 'memory')


def config_root() -> Path:
    return state_root() / 'config'


def runtime_root() -> Path:
    return state_root() / 'runtime'


def prepare() -> Path:
    """Create private directories without following a state-directory symlink."""
    root = state_root()
    for path in (root, root / 'config', root / 'memory', root / 'runtime',
                 root / 'cache', root / 'cache/tmp'):
        if path.is_symlink():
            raise OSError('Refusing symlinked AE state directory')
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    return root


def validate_installation_scope() -> None:
    """A normal install must not capture legacy paths from a different checkout.
    External cache directories (CARGO_TARGET_DIR, HEADROOM_BIN overrides) are warned but allowed.
    """
    paths = [state_root(), memory_root(), ROOT / 'headroom/target',
             ROOT / 'headroom/target/release/headroom',
             _env_path('AGENT_ENHANCEMENTS_API_FILE', ROOT / 'ui.api.json')]
    if os.environ.get('TASK_OBSERVER_WORKSPACE'):
        paths.append(_env_path('TASK_OBSERVER_WORKSPACE', '', absolute=False))
    headroom = os.environ.get('HEADROOM_BIN')
    if headroom:
        paths.append(Path(shutil.which(headroom) or headroom).expanduser())
    external = [p for p in paths if not p.resolve().is_relative_to(ROOT)]
    if external:
        # Warn for external paths but allow known cache overrides
        allowed_external = {'CARGO_TARGET_DIR', 'HEADROOM_BIN'}
        for p in external:
            env_var = None
            for var in allowed_external:
                value = os.environ.get(var)
                if var == 'HEADROOM_BIN' and value:
                    # paths[] holds the PATH-resolved binary for a bare name.
                    value = shutil.which(value) or value
                if value and Path(value).expanduser().resolve() == p.resolve():
                    env_var = var
                    break
            if env_var:
                print(f"Warning: {env_var} points outside checkout ({p}), allowing for shared cache", file=sys.stderr)
            else:
                raise ValueError(f'AE installation requires state, memory, the API file and headroom inside this checkout; external path: {p}')


def environment() -> dict[str, str]:
    """Keep AE caches and temporary work local without relocating host configs."""
    root = prepare()
    cache = root / 'cache'
    return {
        'AGENT_ENHANCEMENTS_STATE_DIR': str(root),
        'AGENT_MEMORY_ROOT': str(memory_root()),
        'AGENT_ENHANCEMENTS_API_FILE': str(_env_path('AGENT_ENHANCEMENTS_API_FILE', ROOT / 'ui.api.json')),
        'TASK_OBSERVER_WORKSPACE': str(_env_path('TASK_OBSERVER_WORKSPACE', memory_root() / 'task-observer', absolute=False)),
        'HEADROOM_BIN': os.environ.get('HEADROOM_BIN', str(ROOT / 'headroom/target/release/headroom')),
        'XDG_CACHE_HOME': str(cache),
        'UV_CACHE_DIR': str(cache / 'uv'),
        'PIP_CACHE_DIR': str(cache / 'pip'),
        'TIKTOKEN_CACHE_DIR': str(cache / 'tiktoken'),
        'HF_HOME': str(cache / 'huggingface'),
        'TORCH_HOME': str(cache / 'torch'),
        'npm_config_cache': str(cache / 'npm'),
        'CARGO_HOME': str(cache / 'cargo'),
        'CARGO_TARGET_DIR': str(ROOT / 'headroom/target'),
        'PUPPETEER_CACHE_DIR': str(cache / 'puppeteer'),
        'PLAYWRIGHT_BROWSERS_PATH': str(cache / 'playwright'),
        # AE modules and venv packages cache beside their checkout-local
        # source. An empty prefix also avoids recompiling system stdlib
        # into a fresh state directory on every native hook invocation.
        'PYTHONPYCACHEPREFIX': '',
        'TMPDIR': str(cache / 'tmp'),
        'TMP': str(cache / 'tmp'),
        'TEMP': str(cache / 'tmp'),
    }


def main() -> None:
    if sys.argv[1:] == ['shell']:
        for key, value in environment().items():
            print('export ' + key + '=' + shlex.quote(value))
    elif sys.argv[1:] == ['runtime']:
        print(runtime_root())
    elif sys.argv[1:] == ['validate']:
        try:
            validate_installation_scope()
        except (OSError, ValueError, RuntimeError) as error:
            raise SystemExit(str(error))
    else:
        raise SystemExit('Usage: project_paths.py shell|runtime|validate')


if __name__ == '__main__':
    main()
