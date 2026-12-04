"""A tiny original for the release-testing tests."""

_count = 0


def ratio(a: float, b: float) -> float:
    return a / b


def slugify(text: str, sep: str = "-") -> str:
    return sep.join(word.lower() for word in text.split())


def inc() -> int:
    global _count
    _count += 1
    return _count


def reset() -> int:
    global _count
    _count = 0
    return _count
