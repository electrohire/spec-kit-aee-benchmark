"""Standalone analysis tools, demoted from the package root (2026-12-02).

These modules were built as program machinery (the R-1/R-2/R-5,
H and C-3 lines), but nothing in the runner or the CLI invokes
them: their only callers are their own tests, and their outputs
are consumed by no run or report path. They live here, explicitly
labelled standalone, instead of presenting as load-bearing harness
machinery in the benchmark_runner package root. Each module keeps
its tests and its behaviour; the demotion changes neither.
"""
