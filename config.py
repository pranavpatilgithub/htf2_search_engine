import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def _load_dotenv(path: Path) -> None:
    """Load key=value environment variables from .env without overriding existing OS env vars."""
    try:
        from dotenv import load_dotenv  # type: ignore
        load_dotenv(path, override=False)
        return
    except ImportError:
        pass

    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv(ENV_PATH)

CONTRACT_VERSION = "agent-search/1"

# Wire byte limits enforced by run-benchmark.sh
MAX_FIND_BYTES = 65536
MAX_INSPECT_BYTES = 65536
MAX_OPEN_BYTES = 262144

# Upstream fetch & search settings (benchmark allows 20s normal, 60s for large sources like 10-Ks)
FETCH_TIMEOUT_SEC = float(os.getenv("FETCH_TIMEOUT_SEC", "25.0"))
SEARCH_TIMEOUT_SEC = float(os.getenv("SEARCH_TIMEOUT_SEC", "12.0"))
MAX_PAGE_BYTES = int(os.getenv("MAX_PAGE_BYTES", str(25 * 1024 * 1024)))
USER_AGENT = os.getenv(
    "ENGINE_USER_AGENT",
    "Mozilla/5.0 (compatible; HTF2AgentSearch/1.0; +https://bench.hack.produck.dev)",
)
SEC_USER_AGENT = os.getenv(
    "SEC_USER_AGENT",
    "HTF2AgentSearch/1.0 (benchmark@produck.dev)",
)

# Cache settings
CACHE_TTL_SEC = int(os.getenv("CACHE_TTL_SEC", "600"))
CACHE_MAX_ENTRIES = int(os.getenv("CACHE_MAX_ENTRIES", "256"))

# Slicing budgets
TARGET_SLICE_TOKENS = int(os.getenv("TARGET_SLICE_TOKENS", "340"))
MAX_SLICE_TOKENS = int(os.getenv("MAX_SLICE_TOKENS", "600"))
MAX_TABLE_SLICE_TOKENS = int(os.getenv("MAX_TABLE_SLICE_TOKENS", "1300"))
MAX_PARSED_SLICES = int(os.getenv("MAX_PARSED_SLICES", "4000"))
MAX_OUTLINE_SLICES = 200
MAX_FIND_RESULTS = 10

# Search provider keys
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
