"""Central path definitions for varunetra-pipeline."""
from pathlib import Path

PIPELINE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = PIPELINE_DIR.parent

SRC_DIR = PIPELINE_DIR / "src"
STAGES_DIR = SRC_DIR / "stages"
ORCHESTRATOR_DIR = SRC_DIR / "orchestrator"
CONFIG_DIR = PIPELINE_DIR / "config"
DATA_DIR = PIPELINE_DIR / "data"

DOWNLOADS_DIR = DATA_DIR / "downloads"
INTERIM_DIR = DATA_DIR / "interim"
CACHE_DIR = DATA_DIR / "cache"
OUTPUTS_DIR = DATA_DIR / "outputs"
LOGS_DIR = DATA_DIR / "logs"

MODEL_PATH = REPO_ROOT / "model" / "best_model.pth"
