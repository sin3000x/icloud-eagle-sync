"""Filename sanitization, collision handling, and readability heuristics."""

import re
from pathlib import Path
from typing import Optional, Tuple

# Characters disallowed or problematic on macOS/HFS+/APFS/iCloud
_INVALID_FS_CHARS = re.compile(r'[/:\x00-\x1f]')

# Patterns strongly indicative of auto-generated / gibberish / camera / hash names
_GIBBERISH_PATTERNS = [
    # Pure hex / UUID / MD5 / SHA / Eagle-like IDs (e.g., a8f3d9c12e4b, 550e8400-e29b-41d4-a716-446655440000)
    re.compile(r'^[0-9a-fA-F]{8,}$'),
    re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'),
    # Camera / phone / screen recording defaults
    re.compile(r'^(IMG|DSC|DSCF|DSCN|MVI|MOV|VID|PXL|DCIM|DJI|GOPR|GX|GH|C|S|P)[_-]?\d{3,}.*$', re.IGNORECASE),
    re.compile(r'^(mmexport|wx_camera|MicroMsg|Screenshot|Screen Shot|RPReplay|FullSizeRender)[_-]?[\d\s._-]*$', re.IGNORECASE),
    # Pure digits / timestamps (e.g., 1700000000123, 20240501_142311, 2024-05-01 14.23.11)
    re.compile(r'^[\d\s._-]{6,}$'),
    # Base36 / random alphanumeric IDs with lots of digits & mixed case (e.g., L8K9X2M4P1Q3)
    re.compile(r'^[A-Z0-9]{8,}$'),
]

_CJK_RE = re.compile(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]')
_WORD_RE = re.compile(r'[a-zA-Z]{3,}')


def sanitize_filename_stem(name: str) -> str:
    """Sanitize a filename stem (without extension) for macOS/iCloud."""
    cleaned = _INVALID_FS_CHARS.sub("_", name).strip()
    cleaned = cleaned.lstrip(".")
    return cleaned or "untitled"


def readability_score(stem: str) -> int:
    """
    Score how human-readable a filename stem looks.
    Higher score = more likely human-curated readable text.
    Negative/zero score = likely auto-generated gibberish / hash / camera ID.
    """
    s = stem.strip()
    if not s:
        return -100

    for pat in _GIBBERISH_PATTERNS:
        if pat.match(s):
            return -50

    score = 0
    cjk_chars = _CJK_RE.findall(s)
    if cjk_chars:
        # CJK characters are a very strong signal of intentional human naming
        score += 40 + min(len(cjk_chars) * 3, 30)

    words = _WORD_RE.findall(s)
    if words:
        # Filter out pure hex-like tokens
        non_hex_words = [w for w in words if not re.fullmatch(r'[a-fA-F]+', w)]
        if non_hex_words:
            score += 20 + min(len(non_hex_words) * 5, 25)

    # Spaces or meaningful separators between words suggest human naming
    if " " in s or "-" in s or "_" in s:
        if score > 0:
            score += 5

    # Penalize high ratio of random digits mixed with letters without CJK
    if not cjk_chars:
        digits = sum(c.isdigit() for c in s)
        letters = sum(c.isalpha() for c in s)
        total = max(len(s), 1)
        if digits / total > 0.55 and len(s) >= 8:
            score -= 30
        # Random mixed-case gibberish like "aB3kP9xQ2m"
        if digits >= 3 and letters >= 3 and " " not in s and len(s) >= 10:
            transitions = sum(
                1 for a, b in zip(s, s[1:])
                if (a.isdigit() != b.isdigit()) or (a.islower() != b.islower())
            )
            if transitions >= 5:
                score -= 40

    return score


def choose_more_readable(icloud_name: str, eagle_name: str) -> Optional[str]:
    """
    Compare readability of icloud_name vs eagle_name.
    Returns:
      "icloud" if icloud_name is clearly more readable,
      "eagle"  if eagle_name is clearly more readable,
      None     if ambiguous (both look readable or both look gibberish).
    """
    s_ic = readability_score(icloud_name)
    s_eg = readability_score(eagle_name)

    # Clear winner: one is readable (>0) and the other is gibberish/weak (<=0),
    # or a large score margin (>= 25).
    if s_ic > 0 and s_eg <= 0:
        return "icloud"
    if s_eg > 0 and s_ic <= 0:
        return "eagle"
    if s_ic - s_eg >= 25:
        return "icloud"
    if s_eg - s_ic >= 25:
        return "eagle"
    return None


def unique_target_path(directory: Path, stem: str, ext: str, ignore_path: Optional[Path] = None) -> Path:
    """
    Return a non-colliding file path in `directory` for `stem.ext`.
    If `ignore_path` matches the candidate (e.g., case-only rename on case-insensitive APFS),
    treat it carefully.
    """
    safe_stem = sanitize_filename_stem(stem)
    ext_clean = ext.lstrip(".")
    candidate = directory / f"{safe_stem}.{ext_clean}"

    if ignore_path is not None and candidate.resolve() == ignore_path.resolve():
        return candidate

    if not candidate.exists():
        return candidate

    counter = 2
    while True:
        alt = directory / f"{safe_stem} ({counter}).{ext_clean}"
        if not alt.exists():
            return alt
        counter += 1
