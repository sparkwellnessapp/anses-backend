"""Pydantic schemas — the boundary types between HTTP and the rest of the system.

Schemas are the contract: requests are validated into them on the way in,
responses are serialized from them on the way out. ORM models never cross
this boundary directly; everything that goes over the wire is a schema.
"""
