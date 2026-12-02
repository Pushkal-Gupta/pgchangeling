"""The original: a tiny Python library we want to port."""


def slugify(text: str, sep: str = "-") -> str:
    return sep.join(word.lower() for word in text.split())


def ratio(a: float, b: float) -> float:
    return a / b
