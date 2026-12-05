"""Clinical status classification and lab-flag interpretation."""

from services.result_schemas import ParsedRange, RangeType, ResultStatus

HIGH_FLAGS = frozenset({"h", "high", "hh"})
LOW_FLAGS = frozenset({"l", "low", "ll"})
CRITICAL_KEYWORDS = ("critical", "panic")


def classify_value(value: float, reference: ParsedRange) -> ResultStatus:
    """Classify a numeric value against its own parsed reference range."""
    if reference.range_type == RangeType.TWO_SIDED:
        if reference.low is not None and value < reference.low:
            return ResultStatus.LOW
        if reference.high is not None and value > reference.high:
            return ResultStatus.HIGH
        return ResultStatus.NORMAL

    if reference.range_type == RangeType.UPPER_ONLY:
        if reference.high is not None and value > reference.high:
            return ResultStatus.HIGH
        return ResultStatus.NORMAL

    if reference.range_type == RangeType.LOWER_ONLY:
        if reference.low is not None and value < reference.low:
            return ResultStatus.LOW
        return ResultStatus.NORMAL

    return ResultStatus.UNKNOWN


def flag_to_status(flag_text: str) -> ResultStatus | None:
    """Convert a printed lab flag token into a ResultStatus, or None if neutral."""
    cleaned = flag_text.strip().lower()
    if cleaned in HIGH_FLAGS:
        return ResultStatus.HIGH
    if cleaned in LOW_FLAGS:
        return ResultStatus.LOW
    return None


def is_critical_flag(flag_text: str) -> bool:
    """Return True if the printed lab flag indicates a critical or panic value."""
    lowered = flag_text.lower()
    return any(keyword in lowered for keyword in CRITICAL_KEYWORDS)
