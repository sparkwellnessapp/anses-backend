"""Core business logic services for the public certificate distribution API.

Services encapsulate logic that spans multiple models or has non-trivial
side effects (GCS, Drive, lifecycle state machines). Thin CRUD stays in
the routers; anything with invariants belongs here.
"""
