"""Errors & Flags (Phase 17): saved rules that find broken rows in a dataset.

An Error is a rule that must hold (cash balance below zero). A Flag is a warning (top 5 sales
with a low margin). Both are a SELECT that returns the broken rows; findata.rules.engine runs
it and keeps one Finding per broken row."""
