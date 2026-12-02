import pytest
import slugs


def test_slugify() -> None:
    assert slugs.slugify("Hello Big World") == "hello-big-world"
    assert slugs.slugify("a  b") == "a-b"
    assert slugs.slugify("A b", sep="_") == "a_b"


def test_ratio() -> None:
    assert slugs.ratio(6, 3) == 2.0
    with pytest.raises(ZeroDivisionError):
        slugs.ratio(1, 0)
