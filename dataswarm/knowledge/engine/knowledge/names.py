"""Normalize mapping search names at the candidate write boundary."""
from __future__ import annotations

import re
import unicodedata


def mapping_source(content: str, payload: dict, source: dict) -> dict:
    """Preserve reviewed synonyms and derive names from explicit mapping labels."""
    labels = [entry["label"] for entry in payload.get("entries", [])]
    # Text-only mappings are valid when physical alignment is still unknown.
    # Recognize explicit code lists; a general definition after ':' is not a label.
    for line in re.split(r"[\n;；]+", content):
        match = re.fullmatch(r"\s*(?:[-*]\s*)?([^:=→：]{2,80})\s*[:：=→]\s*(.+?)\s*[。.]?\s*", line)
        if not match:
            continue
        members = re.split(r"[、,，]+", match[2])
        if len(members) > 1 and all(re.fullmatch(r"\s*[A-Za-z0-9_.-]+\s*", m) for m in members):
            labels.append(match[1])
    names = []
    for label in labels:
        text = unicodedata.normalize("NFKC", label).strip()
        parts = [re.sub(r"\([^)]*\)", "", text).strip(), *re.findall(r"\(([^)]+)\)", text)]
        for name in parts:
            if len(name) >= 2 and name.casefold() not in {n.casefold() for n in names}:
                names.append(name)
    old = set(source.get("mapping_names") or [])
    synonyms = [s for s in source.get("synonyms", []) if s not in old]
    return {**source, "mapping_names": names, "synonyms": list(dict.fromkeys([*synonyms, *names]))}
