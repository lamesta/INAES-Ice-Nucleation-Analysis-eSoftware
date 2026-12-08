"""Data contracts used during migration.

These contracts mirror the current legacy app semantics and help prevent
logic drift while the UI is being rewritten.
"""

CURVES_CORE_COLUMNS = ["Sample", "Freezing.temperature", "nm"]
CURVES_STANDARD_COLUMNS = [
    "Sample",
    "Size",
    "Freezing.temperature",
    "nm",
    "Control",
    "Dilution.factor",
    "Location",
    "FF",
]

METADATA_CORE_COLUMNS = ["Sample"]

# Critical sections that must preserve algorithm parity first.
LOCKED_PARITY_BLOCKS = [
    "RAW analysis / nM normalization formulas",
    "Frozen Fraction filtering semantics",
    "Kneepoint detection and breakpoint ranking",
    "nM10/nM15 LOESS estimation",
]


# Sample type (Environmental / Laboratory) and the values used when a sample
# has no size fraction or no location. They are plain strings so that every
# filter and grouping keeps working; the UI hides a Size / Location selector
# when no sample has a real value.
SAMPLE_TYPE_ENVIRONMENTAL = "environmental"
SAMPLE_TYPE_LABORATORY = "laboratory"
SAMPLE_TYPES = [SAMPLE_TYPE_ENVIRONMENTAL, SAMPLE_TYPE_LABORATORY]
SAMPLE_TYPE_LABELS = {
    SAMPLE_TYPE_ENVIRONMENTAL: "Environmental",
    SAMPLE_TYPE_LABORATORY: "Laboratory",
}
NO_SIZE = "(no size)"
NO_LOCATION = "(none)"


def normalize_sample_type(value):
    """'environmental' / 'laboratory' (also 'env', 'lab', labels), else None."""
    s = str(value if value is not None else "").strip().lower()
    if s in {"environmental", "env", "environment"}:
        return SAMPLE_TYPE_ENVIRONMENTAL
    if s in {"laboratory", "lab"}:
        return SAMPLE_TYPE_LABORATORY
    return None


def has_real_values(values, placeholder) -> bool:
    """True when at least one value differs from the placeholder (NO_SIZE / NO_LOCATION)."""
    for v in values:
        s = str(v if v is not None else "").strip()
        if s and s.lower() != "nan" and s != placeholder:
            return True
    return False
