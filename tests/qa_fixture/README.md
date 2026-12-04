# calc-port

A test fixture for release testing.

```python
from calc_port import ratio, slugify

assert ratio(6, 3) == 2.0
assert slugify("Hello  World") == "hello-world"
```
