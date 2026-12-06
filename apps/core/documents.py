"""Storing and serving documents — TODO 0.3.9b / SEC 2.3, 2.6.

Two operations, both deliberately narrow:

``store()``   validate, strip metadata, write outside the web root, record it.
``open_document()``  authorise, audit, then hand back bytes.

There is no third path. In particular there is no URL that maps to a file on
disk: every read of a minor's medical letter passes an access check and leaves
an audit entry, which is the difference between answering "who looked at this
child's record?" and shrugging.
"""

from __future__ import annotations

import hashlib
import logging

from django.core.exceptions import PermissionDenied
from django.core.files.storage import default_storage

from .audit import record
from .models import AuditLog, Document
from .scoping import Actor
from .uploads import (
    generate_thumbnail,
    strip_image_metadata,
    thumbnail_storage_key,
    validate_upload,
)

logger = logging.getLogger(__name__)

#: Document kinds that always count as sensitive regardless of what the caller
#: says, because misclassifying these is the expensive direction of the error.
ALWAYS_SENSITIVE = {Document.Kind.MEDICAL, Document.Kind.IDENTITY}


def store(
    uploaded_file,
    *,
    organization,
    kind: str,
    actor: Actor,
    subject_person=None,
    retention_until=None,
) -> Document:
    """Validate and store an upload, returning the Document record."""
    file_kind = validate_upload(uploaded_file)

    cleaned = strip_image_metadata(uploaded_file, file_kind)
    if cleaned is not None:
        payload = cleaned.getvalue()
    else:
        uploaded_file.seek(0)
        payload = uploaded_file.read()

    document = Document(
        organization=organization,
        subject_person=subject_person,
        uploaded_by_id=actor.person_id if actor else None,
        kind=kind,
        original_filename=(getattr(uploaded_file, "name", "") or "")[:255],
        content_type=file_kind.mime,
        byte_size=len(payload),
        checksum=hashlib.sha256(payload).hexdigest(),
        is_sensitive=kind in ALWAYS_SENSITIVE,
        retention_until=retention_until,
    )

    from .uploads import generated_storage_name

    document.storage_key = generated_storage_name(document.pk, file_kind)
    document.save()

    from django.core.files.base import ContentFile

    default_storage.save(document.storage_key, ContentFile(payload))

    if kind in (Document.Kind.PHOTO, Document.Kind.PROFILE_PHOTO):
        try:
            thumb_bytes = generate_thumbnail(payload)
            default_storage.save(
                thumbnail_storage_key(document.storage_key),
                ContentFile(thumb_bytes),
            )
        except Exception:
            logger.warning(
                "Failed to generate thumbnail for document %s",
                document.pk,
                exc_info=True,
            )

    record(
        AuditLog.Action.CREATE,
        actor=actor,
        subject=document,
        organization_id=organization.pk,
        note=f"uploaded {kind}",
    )
    return document


def may_read(actor: Actor, document: Document, *, governance_model: str) -> bool:
    """Whether this actor may read this document.

    Deliberately conservative: sensitive documents require the medical-view
    permission, everything else requires being able to view the subject.
    """
    from apps.identity.models import StudentProfile
    from apps.identity.permissions import ROLE_ACTIONS, Action, can

    if actor is None or actor.is_anonymous:
        return False
    if document.organization_id != actor.organization_id:
        return False
    if document.kind == Document.Kind.EVENT_IMAGE:
        # ⚠ A poster or a payment QR an administrator uploaded to show the
        # public. Anyone in the organisation may see it; the public route
        # serves it separately, keyed on the event token.
        return True

    if document.kind == Document.Kind.EVENT_ATTACHMENT:
        # ⚠ Uploaded by a member of the public and never shown back to one.
        # Only somebody who can administer the organisation may open it.
        return any(Action.ORG_EDIT in ROLE_ACTIONS.get(role, set()) for role, _s, _d in actor.roles)

    if document.kind == Document.Kind.PROFILE_PHOTO:
        # ⚠ No consent record. See Document.Kind.PROFILE_PHOTO: this is a staff
        # profile picture, not a child's photograph, and whoever may view the
        # person may see it.
        if document.subject_person_id is None:
            return False
        # ⚠ Your own picture, always. Person carries no dojo, so PERSON_VIEW
        # below grants only to organisation-scoped roles — without this line an
        # instructor can upload their own photograph and then be refused it.
        if actor.person_id is not None and actor.person_id == document.subject_person_id:
            return True
        from apps.identity.models import Person

        subject = (
            Person.objects.for_organization(document.organization_id)
            .filter(pk=document.subject_person_id)
            .first()
        )
        return subject is not None and can(
            actor, Action.PERSON_VIEW, subject, governance_model=governance_model
        )

    if document.kind == Document.Kind.PHOTO:
        from apps.core.cache_utils import get_active_policies
        from apps.identity.models import (
            ConsentRecord,
            GovernanceModel,
        )
        from apps.identity.visibility import is_org_scoped_only

        if governance_model == GovernanceModel.FEDERATED and is_org_scoped_only(actor):
            return False
        if document.subject_person_id is None:
            return False
        policy = get_active_policies(document.organization_id).get(ConsentRecord.Type.PHOTO)
        if policy is None:
            return False
        granted = (
            ConsentRecord.objects.for_organization(document.organization_id)
            .filter(
                person_id=document.subject_person_id,
                consent_type=ConsentRecord.Type.PHOTO,
                version=policy.version,
            )
            .order_by("-granted_at", "-created_at")
            .values_list("granted", flat=True)
            .first()
        )
        if not granted:
            return False

    subject = document.subject_person
    required = Action.MEDICAL_VIEW if document.is_sensitive else Action.PERSON_VIEW
    if subject is None:
        # Organisation-authored documents such as the current waiver have no
        # student subject. A same-tenant scoped role holding the permission may
        # read them; the document contains no individual PII.
        return any(required in ROLE_ACTIONS.get(role, set()) for role, _scope, _dojo in actor.roles)
    try:
        target = subject.student_profile
    except StudentProfile.DoesNotExist:
        target = subject
    return can(actor, required, target, governance_model=governance_model)


def open_document(
    actor: Actor,
    document: Document,
    *,
    governance_model: str,
    preauthorized: bool = False,
    storage_key: str | None = None,
) -> bytes:
    """Authorise, audit, and return the file's bytes.

    Raises ``PermissionDenied``. The denial is audited too — repeated refusals
    against documents belonging to one child is exactly the pattern SEC §2.6
    wants alerting on.
    """
    permitted = (
        True if preauthorized else may_read(actor, document, governance_model=governance_model)
    )

    record(
        AuditLog.Action.VIEW,
        actor=actor,
        subject=document,
        organization_id=document.organization_id,
        note="document read" if permitted else "document read DENIED",
    )

    if not permitted:
        raise PermissionDenied("You may not read this document.")

    with default_storage.open(storage_key or document.storage_key, "rb") as handle:
        return handle.read()


def download_headers(document: Document) -> dict[str, str]:
    """Response headers for serving a document.

    ``attachment`` rather than ``inline``: a PDF rendered in-page runs its own
    JavaScript in our origin. The sandbox CSP is belt and braces on top.
    """
    return {
        "Content-Type": document.content_type,
        "Content-Disposition": f'attachment; filename="{_safe_filename(document)}"',
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
    }


def _safe_filename(document: Document) -> str:
    """Strip anything that could break out of the header or the filesystem."""
    name = document.original_filename or "document"
    cleaned = "".join(c for c in name if c.isalnum() or c in "._- ")
    return cleaned.strip() or "document"
