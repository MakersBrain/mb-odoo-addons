#!/usr/bin/env python3
"""Compose the unsigned control-plane admission payload from qualified metadata.

No evidence is synthesized here: extension metadata must already contain observed
runtime and extension evidence. The caller signs these exact bytes and appends
the immutable admission_signature reference before publication.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re


def canonical(value):
    if isinstance(value, float):
        raise ValueError("floating-point manifest values are unsupported")
    if isinstance(value, dict):
        return "{" + ",".join(canonical(k) + ":" + canonical(value[k]) for k in sorted(value, key=lambda k: k.encode("utf-16be"))) + "}"
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def compose(metadata, release_id, built_at, capability_registry_version, schema_epoch, upgradeable_from):
    if metadata.get("schema") != "makersbrain.odoo.extension-release.v2":
        raise ValueError("qualified extension v2 metadata is required")
    if not re.fullmatch(r"odoo-\d{4}\.\d{2}\.\d{2}-[a-f0-9]{7,64}", release_id):
        raise ValueError("invalid release identity")
    if not re.fullmatch(r"[a-f0-9]{40,64}", metadata["source"]["commit"]):
        raise ValueError("source must be a full commit or development snapshot digest")
    if datetime.fromisoformat(built_at.replace("Z", "+00:00")).tzinfo is None:
        raise ValueError("build timestamp must include a timezone")
    if capability_registry_version < 1 or schema_epoch < 1:
        raise ValueError("registry version and schema epoch must be positive")
    sources = sorted(set(upgradeable_from))
    if release_id in sources:
        raise ValueError("a release cannot upgrade from itself")
    result = {key: metadata[key] for key in ("odoo_runtime", "extension_bundle", "pair_qualifications", "addons", "locked_dependencies", "bridge_contract_digest")}
    result.update({"schema_version": 2, "release_id": release_id, "source_commit": metadata["source"]["commit"], "built_at": built_at, "upgradeable_from": sources, "database_runtime_compatibility": {source: "none" for source in sources}, "bridge_contract": "mb_control/v1", "schema_epoch": schema_epoch, "change_class": "C", "required_postconditions": ["registry_load", "installed_versions", "health"], "capability_registry_version": capability_registry_version})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--built-at", required=True)
    parser.add_argument("--capability-registry-version", required=True, type=int)
    parser.add_argument("--schema-epoch", required=True, type=int)
    parser.add_argument("--upgradeable-from", action="append", default=[])
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = compose(json.loads(args.metadata.read_text()), args.release_id, args.built_at, args.capability_registry_version, args.schema_epoch, args.upgradeable_from)
    args.output.write_bytes(canonical(result).encode())


if __name__ == "__main__":
    main()
