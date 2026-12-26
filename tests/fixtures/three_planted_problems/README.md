# Three planted problems fixture

This intentionally small fixture contains three safe, deterministic static-analysis findings:

1. `average` can divide by zero for an empty input.
2. `add_label` uses a mutable list as a default argument.
3. `read_setting` catches every exception and silently discards it.

The fixture is for report-quality evaluation only. It must not be executed as part of AURA's project inspection.
