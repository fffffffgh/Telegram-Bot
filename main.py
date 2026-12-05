# main.py
import yaml, os
from core.registry import SourceRegistry
from core.orchestrator import SearchOrchestrator

def load_env_vars(cfg: dict) -> dict:
    """Подстановка ${VAR} из environment."""
    def _sub(v):
        if isinstance(v, str) and v.startswith("${") and v.endswith("}"):
            return os.environ.get(v[2:-1], "")
        return v
    return {k: _sub(v) for k, v in cfg.items()}

with open("config/sources.yaml") as f:
    raw = yaml.safe_load(f)

registry = SourceRegistry()
registry.load_from_config(raw)

orchestrator = SearchOrchestrator(
    registry,
    timeout=raw["global"]["timeout_sec"],
)