#!/usr/bin/env python3
"""Export pure reference API data; never reads credentials or starts services."""
import argparse
import json
from pathlib import Path
import sys

workspace = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(workspace.parents[1] / "src"))
from camc_pkg import api_store as store, api_metadata as metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    migrated = {"providers": {store.DEFAULT_PROVIDER: {}}, "apis": {}}
    store.merge_curated_apis(migrated)
    policy = {
        "seed": store._default_seed(),
        "curated_order": [row[0] for row in store.CURATED_APIS],
        "curated_codex_reasoning": store.CURATED_CODEX_REASONING,
        "metadata_fallbacks": metadata.CURATED_METADATA_FALLBACKS,
        "display_names": metadata.DISPLAY_NAMES,
        "default_reasoning": metadata._default_reasoning_profile(),
        "existing_provider_defaults": migrated["providers"][store.DEFAULT_PROVIDER],
    }
    encoded = json.dumps(policy, ensure_ascii=False, indent=2) + "\n"
    target = workspace / "crates/cam-core/assets/api-policy.json"
    if args.check:
        if not target.is_file() or target.read_text() != encoded:
            raise SystemExit("API policy drift; run scripts/export-api-policy.py")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(encoded)


if __name__ == "__main__":
    main()
