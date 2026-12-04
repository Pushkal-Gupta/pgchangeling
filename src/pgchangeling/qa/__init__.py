"""Release testing: 24 techniques, a report per package (``qa/report.json``) and a gate.

The Python original is the oracle. Black-box and gray-box cases are recorded on it as tapes
and replayed on the port; white-box measures are taken on both sides where tools allow.
See :mod:`pgchangeling.qa.model` for the report contract and :mod:`pgchangeling.qa.spec` for
the per-package spec.
"""
