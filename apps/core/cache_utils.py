"""Shared cache key builders, read-through helpers, and transaction-safe invalidation."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from django.core.cache import cache
from django.db import transaction

CACHE_TTL = 300


@dataclass(frozen=True)
class ActivePolicy:
    """Lightweight cached representation of an active ConsentPolicy row."""

    id: UUID
    consent_type: str
    version: str
    document_id: UUID | None = None

    @property
    def pk(self) -> UUID:
        return self.id


def actor_roles_key(person_id: Any) -> str:
    return f"bokydojo:actor_roles:v1:{person_id}"


def dojo_tz_key(dojo_id: Any) -> str:
    return f"bokydojo:dojo_tz:v1:{dojo_id}"


def org_meta_key(org_id: Any) -> str:
    return f"bokydojo:org_meta:v1:{org_id}"


def active_policies_key(org_id: Any) -> str:
    return f"bokydojo:active_policies:v1:{org_id}"


def setting_version_key(org_id: Any) -> str:
    scope = str(org_id) if org_id else "global"
    return f"bokydojo:setting_ver:v1:{scope}"


def invalidate_key(key: str) -> None:
    """Invalidate immediately and again on transaction commit when in an atomic block."""
    cache.delete(key)
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(lambda k=key: cache.delete(k))


def invalidate_keys(keys: Iterable[str]) -> None:
    key_list = [k for k in dict.fromkeys(keys) if k]
    if not key_list:
        return
    cache.delete_many(key_list)
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(lambda ks=key_list: cache.delete_many(ks))


def get_setting_version(org_id: Any) -> str:
    key = setting_version_key(org_id)
    ver = cache.get(key)
    if not ver:
        ver = uuid4().hex
        cache.set(key, ver, CACHE_TTL)
    return str(ver)


def bump_setting_version(org_id: Any) -> str:
    key = setting_version_key(org_id)
    ver = uuid4().hex
    cache.set(key, ver, CACHE_TTL)
    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(lambda k=key: cache.delete(k))
    return ver


def get_org_meta(org_id: Any) -> dict[str, Any] | None:
    """Return cached non-sensitive metadata for an Organization."""
    if not org_id:
        return None
    key = org_meta_key(org_id)
    cached = cache.get(key)
    if cached is not None:
        return cached

    from apps.identity.models import GovernanceModel, Organization

    row = (
        Organization.objects.filter(pk=org_id)
        .values(
            "id",
            "name",
            "slug",
            "governance_model",
            "country",
            "default_timezone",
            "default_currency",
            "is_active",
        )
        .first()
    )
    if row is None:
        return None

    meta = {
        "id": str(row["id"]),
        "name": row["name"],
        "slug": row["slug"],
        "governance_model": row["governance_model"],
        "is_federated": row["governance_model"] == GovernanceModel.FEDERATED,
        "country": row["country"],
        "default_timezone": row["default_timezone"],
        "default_currency": row["default_currency"],
        "is_active": bool(row["is_active"]),
    }
    cache.set(key, meta, CACHE_TTL)
    return meta


def get_active_policies(org_id: Any) -> dict[str, ActivePolicy]:
    """Return cached map of consent_type -> ActivePolicy for an organisation."""
    if not org_id:
        return {}
    key = active_policies_key(org_id)
    cached = cache.get(key)
    if cached is not None:
        return {
            ctype: ActivePolicy(
                id=UUID(item["id"]),
                consent_type=ctype,
                version=str(item["version"]),
                document_id=UUID(item["document_id"]) if item["document_id"] else None,
            )
            for ctype, item in cached.items()
        }

    from apps.identity.models import ConsentPolicy

    rows = (
        ConsentPolicy.objects.for_organization(org_id)
        .filter(is_active=True)
        .values("id", "consent_type", "version", "document_id")
    )
    raw_map: dict[str, dict[str, Any]] = {}
    result: dict[str, ActivePolicy] = {}
    for row in rows:
        ctype = row["consent_type"]
        version = str(row["version"])
        raw_map[ctype] = {
            "id": str(row["id"]),
            "version": version,
            "document_id": str(row["document_id"]) if row["document_id"] else None,
        }
        result[ctype] = ActivePolicy(
            id=row["id"],
            consent_type=ctype,
            version=version,
            document_id=row["document_id"],
        )

    cache.set(key, raw_map, CACHE_TTL)
    return result
