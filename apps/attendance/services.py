"""Attendance services — TODO 1.5.1/1.5.3/1.5.4/1.5.5, plan §4.5.

``mark_attendance`` is the only sanctioned way to write an ``AttendanceRecord``.
It is idempotent, it is the place the retroactive-edit permission is enforced,
and it is what the roster UI, the kiosk (TODO 1.7) and the offline sync endpoint
(TODO 1.6.3) all call, so those three cannot drift apart.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from apps.core import audit
from apps.core.scoping import Actor
from apps.core.setting_registry import ATTENDANCE_CATCHUP_WINDOW_DAYS
from apps.core.setting_resolver import ScopeChain, resolve
from apps.core.timezones import dojo_zone
from apps.identity.models import Enrollment, GovernanceModel, Person
from apps.identity.permissions import Action, require
from apps.scheduling.models import ClassSession

from .models import AttendanceRecord

DEFAULT_CATCH_UP_WINDOW_DAYS = 14


@dataclass
class RosterEntry:
    """One line of the roster: a student and their mark, if any yet."""

    student: Person
    record: AttendanceRecord | None
    is_visitor: bool = False

    @property
    def status(self) -> str:
        return self.record.status if self.record else ""

    @property
    def is_marked(self) -> bool:
        return self.record is not None

    @property
    def version(self) -> str:
        return self.record.updated_at.isoformat() if self.record else ""


def _governance_of(session: ClassSession) -> str:
    return session.dojo.organization.governance_model or GovernanceModel.CENTRAL


def _locked_session(session: ClassSession, actor: Actor) -> ClassSession:
    """Serialize all canonical attendance writers for one class session."""
    return (
        ClassSession.objects.for_actor(actor)
        .select_for_update()
        .select_related("dojo", "dojo__organization", "template")
        .get(pk=session.pk)
    )


def _session_local_date(session: ClassSession) -> datetime.date:
    return session.starts_at.astimezone(dojo_zone(session.dojo)).date()


def _is_retroactive(session: ClassSession) -> bool:
    """True once the class's own day is over in its own timezone.

    Marking a class you have just taught is the normal path and must not need an
    elevated permission; going back to last Tuesday is a different act.
    """
    today = timezone.now().astimezone(dojo_zone(session.dojo)).date()
    return _session_local_date(session) < today


def catch_up_window_days(session: ClassSession) -> int:
    """Return this dojo's bounded window for initially marking a missed class."""
    raw = resolve(
        ATTENDANCE_CATCHUP_WINDOW_DAYS.key,
        ScopeChain(organization_id=session.dojo.organization_id, dojo_id=session.dojo_id),
    )
    try:
        return max(1, min(int(raw), 365))
    except (TypeError, ValueError):
        return DEFAULT_CATCH_UP_WINDOW_DAYS


def is_catch_up_eligible(
    *,
    session: ClassSession,
    unmarked: bool | None = None,
    now: datetime.datetime | None = None,
) -> bool:
    """Whether a still-unmarked recent session may be filled in from memory.

    This is deliberately narrower than a retroactive edit: it allows only an
    initial roster, in the configured window. Corrections still require the
    elevated ``attendance.edit_retroactive`` permission.
    """
    now = now or timezone.now()
    local_today = now.astimezone(dojo_zone(session.dojo)).date()
    session_date = _session_local_date(session)
    if (
        session.status != ClassSession.Status.SCHEDULED
        or session_date >= local_today
        or session_date < local_today - datetime.timedelta(days=catch_up_window_days(session))
    ):
        return False

    if unmarked is None:
        unmarked = (
            not AttendanceRecord.objects.for_organization(session.dojo.organization_id)
            .filter(session=session)
            .exists()
        )
    return unmarked


def _has_live_enrollment(session: ClassSession, student: Person) -> bool:
    return (
        Enrollment.objects.for_organization(session.dojo.organization_id)
        .filter(student=student, dojo=session.dojo, ended_on__isnull=True)
        .exists()
    )


def session_roster(*, session: ClassSession, actor: Actor) -> list[RosterEntry]:
    """Who to show on the roster for this session — TODO 1.5.2.

    Students with a live enrolment at the session's dojo, plus anyone already
    marked (a visitor from another dojo, or somebody who has since left, whose
    mark must not vanish from the screen it was made on).
    """
    require(actor, Action.ATTENDANCE_VIEW, session, governance_model=_governance_of(session))

    records = {
        record.student_id: record
        for record in AttendanceRecord.objects.for_actor(actor)
        .filter(session=session)
        .select_related("student")
    }

    enrolled = list(
        Person.objects.for_actor(actor)
        .filter(
            enrollments__dojo=session.dojo,
            enrollments__ended_on__isnull=True,
            enrollments__status=Enrollment.Status.ACTIVE,
        )
        .order_by("family_name", "given_name")
    )
    enrolled_ids = {person.pk for person in enrolled}

    entries = [RosterEntry(student=person, record=records.get(person.pk)) for person in enrolled]
    entries.extend(
        RosterEntry(student=record.student, record=record, is_visitor=True)
        for student_id, record in records.items()
        if student_id not in enrolled_ids
    )
    return entries


@transaction.atomic
def mark_attendance(
    *,
    session: ClassSession,
    student: Person,
    status: str,
    actor: Actor,
    method: str = AttendanceRecord.Method.ROSTER,
    client_generated_id: str = "",
    note: str = "",
    marked_at: datetime.datetime | None = None,
    _allow_unmarked_catch_up: bool = False,
) -> tuple[AttendanceRecord, bool]:
    """Record or correct one student's attendance. Returns ``(record, created)``.

    Idempotent twice over:

    * A replayed ``client_generated_id`` returns the stored record untouched, so
      an offline queue flushed twice does not double-write or overwrite a later
      correction.
    * Absent that id, the (session, student) pair is updated in place rather than
      duplicated — there is exactly one answer to "was this student here".
    """
    require(actor, Action.ATTENDANCE_RECORD, session, governance_model=_governance_of(session))
    session = _locked_session(session, actor)

    if client_generated_id:
        replay = (
            AttendanceRecord.objects.for_actor(actor)
            .filter(client_generated_id=client_generated_id)
            .first()
        )
        if replay is not None:
            return replay, False

    # Visiting is derived from enrollment, never trusted from a client. Treat an
    # explicit visiting input as present and let the enrollment check decide.
    if status == AttendanceRecord.Status.VISITING:
        status = AttendanceRecord.Status.PRESENT

    # Marking someone who is not enrolled here is legitimate — a seminar guest,
    # a student from the other branch — but it is recorded as visiting so the
    # host dojo's own numbers do not quietly absorb them (plan §4.3).
    if status in (
        AttendanceRecord.Status.PRESENT,
        AttendanceRecord.Status.LATE,
    ) and not _has_live_enrollment(session, student):
        status = AttendanceRecord.Status.VISITING

    existing = (
        AttendanceRecord.objects.for_actor(actor).filter(session=session, student=student).first()
    )

    if existing is None:
        if _is_retroactive(session) and not _allow_unmarked_catch_up:
            require(
                actor,
                Action.ATTENDANCE_EDIT_RETROACTIVE,
                session,
                governance_model=_governance_of(session),
            )
        record = AttendanceRecord(
            session=session,
            student=student,
            status=status,
            method=method,
            marked_by_id=actor.person_id,
            marked_at=marked_at or timezone.now(),
            client_generated_id=client_generated_id,
            note=note[:255],
            created_by_id=actor.person_id,
        )
        # Constraint validation is left to the database: it queries through the
        # tenant-scoped default manager, which refuses an unscoped read.
        record.full_clean(validate_unique=False, validate_constraints=False)
        record.save()
        audit.record_change("create", record, actor=actor)
        return record, True

    unchanged = existing.status == status and existing.note == note[:255]
    if unchanged:
        return existing, False

    # Changing an answer already given is the sensitive act, and after the day is
    # over it is a different permission (TODO 1.5.5).
    if _is_retroactive(session):
        require(
            actor,
            Action.ATTENDANCE_EDIT_RETROACTIVE,
            session,
            governance_model=_governance_of(session),
        )

    before = audit.snapshot(existing)
    existing.status = status
    existing.method = method
    existing.marked_by_id = actor.person_id
    existing.marked_at = marked_at or timezone.now()
    existing.note = note[:255]
    existing.save(
        update_fields=["status", "method", "marked_by", "marked_at", "note", "updated_at"]
    )
    audit.record_change("update", existing, before=before, actor=actor, note="attendance corrected")
    return existing, False


@transaction.atomic
def mark_session(
    *,
    session: ClassSession,
    statuses: dict,
    actor: Actor,
    method: str = AttendanceRecord.Method.ROSTER,
    client_ids: dict | None = None,
    allow_catch_up: bool = False,
) -> dict:
    """Apply a whole roster in one call — the roster UI's save path.

    ``statuses`` maps student id to status. Anything omitted is left exactly as
    it was: a half-finished roster must not silently mark the rest absent.
    """
    client_ids = client_ids or {}
    require(actor, Action.ATTENDANCE_RECORD, session, governance_model=_governance_of(session))
    session = _locked_session(session, actor)
    if not statuses:
        return {"created": 0, "updated": 0}

    normalized_statuses: dict = {}
    normalized_client_ids: dict = {}
    for raw_sid, status in statuses.items():
        try:
            sid = raw_sid if hasattr(raw_sid, "hex") else uuid.UUID(str(raw_sid))
        except (ValueError, TypeError):
            continue
        normalized_statuses[sid] = status
        if raw_sid in client_ids:
            normalized_client_ids[sid] = client_ids[raw_sid]
        elif sid in client_ids:
            normalized_client_ids[sid] = client_ids[sid]

    if not normalized_statuses:
        complete_session(session, actor=actor)
        return {"created": 0, "updated": 0}

    catch_up = allow_catch_up and is_catch_up_eligible(session=session)
    retroactive = _is_retroactive(session)
    roster_entries = session_roster(session=session, actor=actor)
    roster = {entry.student.pk: entry.student for entry in roster_entries}

    missing_ids = [sid for sid in normalized_statuses if sid not in roster]
    visitors = (
        {
            person.pk: person
            for person in Person.objects.for_organization(session.dojo.organization_id).filter(
                pk__in=missing_ids
            )
        }
        if missing_ids
        else {}
    )
    resolved_students: dict = {}
    for sid in normalized_statuses:
        student = roster.get(sid) or visitors.get(sid)
        if student is not None:
            resolved_students[sid] = student

    if not resolved_students:
        complete_session(session, actor=actor)
        return {"created": 0, "updated": 0}

    non_empty_cids = [
        cid for sid, cid in normalized_client_ids.items() if sid in resolved_students and cid
    ]
    replays_by_cid = (
        {
            rec.client_generated_id: rec
            for rec in AttendanceRecord.objects.for_actor(actor)
            .select_for_update()
            .filter(client_generated_id__in=non_empty_cids)
        }
        if non_empty_cids
        else {}
    )

    existing_by_student = {
        rec.student_id: rec
        for rec in AttendanceRecord.objects.for_actor(actor)
        .select_for_update()
        .filter(session=session, student_id__in=list(resolved_students))
    }

    needs_enrollment_check = [
        sid
        for sid, raw_status in normalized_statuses.items()
        if sid in resolved_students
        and raw_status
        in (
            AttendanceRecord.Status.PRESENT,
            AttendanceRecord.Status.LATE,
        )
    ]
    live_enrolled_ids = (
        set(
            Enrollment.objects.for_organization(session.dojo.organization_id)
            .filter(dojo=session.dojo, ended_on__isnull=True, student_id__in=needs_enrollment_check)
            .values_list("student_id", flat=True)
        )
        if needs_enrollment_check
        else set()
    )

    governance = _governance_of(session)
    now = timezone.now()
    to_create: list[AttendanceRecord] = []
    to_update: list[AttendanceRecord] = []
    audit_entries: list[tuple[str, AttendanceRecord, dict | None, str]] = []
    checked_retroactive_create = False
    checked_retroactive_update = False
    created = updated = 0

    for student_id, raw_status in normalized_statuses.items():
        student = resolved_students.get(student_id)
        if student is None:
            continue

        cid = normalized_client_ids.get(student_id, "")
        if cid and cid in replays_by_cid:
            updated += 1
            continue

        status = raw_status
        if status == AttendanceRecord.Status.VISITING:
            status = AttendanceRecord.Status.PRESENT
        if (
            status in (AttendanceRecord.Status.PRESENT, AttendanceRecord.Status.LATE)
            and student_id not in live_enrolled_ids
        ):
            status = AttendanceRecord.Status.VISITING

        existing = existing_by_student.get(student_id)
        if existing is None:
            if retroactive and not catch_up and not checked_retroactive_create:
                require(
                    actor,
                    Action.ATTENDANCE_EDIT_RETROACTIVE,
                    session,
                    governance_model=governance,
                )
                checked_retroactive_create = True
            record = AttendanceRecord(
                session=session,
                student=student,
                status=status,
                method=method,
                marked_by_id=actor.person_id,
                marked_at=now,
                client_generated_id=cid,
                note="",
                created_by_id=actor.person_id,
                updated_at=now,
            )
            record.full_clean(validate_unique=False, validate_constraints=False)
            to_create.append(record)
            existing_by_student[student_id] = record
            if cid:
                replays_by_cid[cid] = record
            audit_entries.append(("create", record, None, ""))
            created += 1
            continue

        if existing.status == status and existing.note == "":
            updated += 1
            continue

        if retroactive and not checked_retroactive_update:
            require(
                actor,
                Action.ATTENDANCE_EDIT_RETROACTIVE,
                session,
                governance_model=governance,
            )
            checked_retroactive_update = True

        before = audit.snapshot(existing)
        existing.status = status
        existing.method = method
        existing.marked_by_id = actor.person_id
        existing.marked_at = now
        existing.note = ""
        existing.updated_at = now
        if existing not in to_update and existing not in to_create:
            to_update.append(existing)
        audit_entries.append(("update", existing, before, "attendance corrected"))
        updated += 1

    if to_create:
        AttendanceRecord.objects.for_actor(actor).bulk_create(to_create)
    for rec in to_update:
        rec.save(update_fields=["status", "method", "marked_by", "marked_at", "note", "updated_at"])
    if audit_entries:
        audit.record_changes_bulk(audit_entries, actor=actor)

    complete_session(session, actor=actor)
    return {"created": created, "updated": updated}


def complete_session(session, *, actor) -> bool:
    """Mark a class taught, and draft its timesheet lines — TODO 1.5.6, 1.9.3.

    Returns True if the session transitioned. A cancelled session stays
    cancelled; a completed one is not completed twice.

    ⚠ One place, called by every path that means "a class was just marked": the
    roster save, the offline sync, and the kiosk. The kiosk originally did not
    complete its sessions at all, so a class checked in entirely on the door
    stayed SCHEDULED for ever and never produced a timesheet line.

    ⚠ Deliberately **not** called by the importer. Historical attendance is a
    record of the past, not a payroll event — see apps/staffing/timesheets.py.
    """
    from apps.staffing.timesheets import draft_for_session

    if session.status != ClassSession.Status.SCHEDULED:
        return False
    session.status = ClassSession.Status.COMPLETED
    session.save(update_fields=["status", "updated_at"])
    draft_for_session(session, actor=actor)
    return True


def attendance_version(record: AttendanceRecord | None) -> str:
    """Opaque optimistic-concurrency version exposed to the roster client."""
    return record.updated_at.isoformat() if record is not None else ""


@transaction.atomic
def sync_session_marks(
    *,
    session: ClassSession,
    marks: list[dict],
    actor: Actor,
) -> list[dict]:
    """Apply offline marks without overwriting a newer server-side correction.

    Each mark contains the version visible when the roster was loaded. A reused
    client id is an idempotent replay. A different client id with a stale base
    version is a conflict and leaves the current record untouched.
    """
    require(actor, Action.ATTENDANCE_RECORD, session, governance_model=_governance_of(session))
    session = _locked_session(session, actor)
    if not marks:
        return []

    catch_up = is_catch_up_eligible(session=session)
    retroactive = _is_retroactive(session)
    governance = _governance_of(session)
    roster = {
        entry.student.pk: entry.student for entry in session_roster(session=session, actor=actor)
    }

    on_roster_marks = [mark for mark in marks if mark["student_id"] in roster]
    client_ids = [
        mark["client_generated_id"] for mark in on_roster_marks if mark.get("client_generated_id")
    ]
    replays_by_cid = (
        {
            rec.client_generated_id: rec
            for rec in AttendanceRecord.objects.for_actor(actor)
            .select_for_update()
            .filter(client_generated_id__in=client_ids)
        }
        if client_ids
        else {}
    )

    on_roster_student_ids = list({mark["student_id"] for mark in on_roster_marks})
    existing_by_student = (
        {
            rec.student_id: rec
            for rec in AttendanceRecord.objects.for_actor(actor)
            .select_for_update()
            .filter(session=session, student_id__in=on_roster_student_ids)
        }
        if on_roster_student_ids
        else {}
    )

    needs_enrollment_check = [
        mark["student_id"]
        for mark in on_roster_marks
        if mark["status"]
        in (
            AttendanceRecord.Status.PRESENT,
            AttendanceRecord.Status.LATE,
        )
    ]
    live_enrolled_ids = (
        set(
            Enrollment.objects.for_organization(session.dojo.organization_id)
            .filter(dojo=session.dojo, ended_on__isnull=True, student_id__in=needs_enrollment_check)
            .values_list("student_id", flat=True)
        )
        if needs_enrollment_check
        else set()
    )

    now = timezone.now()
    to_create: list[AttendanceRecord] = []
    to_update: list[AttendanceRecord] = []
    audit_entries: list[tuple[str, AttendanceRecord, dict | None, str]] = []
    staged: list[tuple[dict, AttendanceRecord | None]] = []
    checked_retroactive_create = False
    checked_retroactive_update = False
    applied_any = False

    for mark in marks:
        student_id = mark["student_id"]
        requested_status = mark["status"]
        client_id = mark["client_generated_id"]
        base_version = mark.get("base_version", "")
        student = roster.get(student_id)
        if student is None:
            staged.append(
                (
                    {
                        "student_id": str(student_id),
                        "state": "conflict",
                        "reason": "student_not_on_roster",
                    },
                    None,
                )
            )
            continue

        replay = replays_by_cid.get(client_id) if client_id else None
        if replay is not None:
            if replay.session_id == session.pk and replay.student_id == student_id:
                staged.append(
                    (
                        {
                            "student_id": str(student_id),
                            "state": "replayed",
                            "status": replay.status,
                            "version": attendance_version(replay),
                        },
                        None,
                    )
                )
            else:
                staged.append(
                    (
                        {
                            "student_id": str(student_id),
                            "state": "conflict",
                            "reason": "client_id_collision",
                        },
                        None,
                    )
                )
            continue

        existing = existing_by_student.get(student_id)
        current_version = attendance_version(existing)
        if existing is not None and existing.status == requested_status:
            staged.append(
                (
                    {
                        "student_id": str(student_id),
                        "state": "unchanged",
                        "status": existing.status,
                        "version": current_version,
                    },
                    None,
                )
            )
            continue
        if current_version != base_version:
            staged.append(
                (
                    {
                        "student_id": str(student_id),
                        "state": "conflict",
                        "reason": "record_changed",
                        "status": existing.status if existing else "",
                        "version": current_version,
                    },
                    None,
                )
            )
            continue

        effective_status = requested_status
        if effective_status == AttendanceRecord.Status.VISITING:
            effective_status = AttendanceRecord.Status.PRESENT
        if (
            effective_status in (AttendanceRecord.Status.PRESENT, AttendanceRecord.Status.LATE)
            and student_id not in live_enrolled_ids
        ):
            effective_status = AttendanceRecord.Status.VISITING

        if existing is None:
            if retroactive and not catch_up and not checked_retroactive_create:
                require(
                    actor,
                    Action.ATTENDANCE_EDIT_RETROACTIVE,
                    session,
                    governance_model=governance,
                )
                checked_retroactive_create = True
            record = AttendanceRecord(
                session=session,
                student=student,
                status=effective_status,
                method=AttendanceRecord.Method.ROSTER,
                marked_by_id=actor.person_id,
                marked_at=now,
                client_generated_id=client_id,
                note="",
                created_by_id=actor.person_id,
                updated_at=now,
            )
            record.full_clean(validate_unique=False, validate_constraints=False)
            to_create.append(record)
            existing_by_student[student_id] = record
            if client_id:
                replays_by_cid[client_id] = record
            audit_entries.append(("create", record, None, ""))
        else:
            record = existing
            if existing.status != effective_status or existing.note != "":
                if retroactive and not checked_retroactive_update:
                    require(
                        actor,
                        Action.ATTENDANCE_EDIT_RETROACTIVE,
                        session,
                        governance_model=governance,
                    )
                    checked_retroactive_update = True
                before = audit.snapshot(existing)
                existing.status = effective_status
                existing.method = AttendanceRecord.Method.ROSTER
                existing.marked_by_id = actor.person_id
                existing.marked_at = now
                existing.note = ""
                existing.updated_at = now
                if existing not in to_update and existing not in to_create:
                    to_update.append(existing)
                audit_entries.append(("update", existing, before, "attendance corrected"))

        applied_any = True
        staged.append(
            (
                {
                    "student_id": str(student_id),
                    "state": "applied",
                },
                record,
            )
        )

    if to_create:
        AttendanceRecord.objects.for_actor(actor).bulk_create(to_create)
    for rec in to_update:
        rec.save(update_fields=["status", "method", "marked_by", "marked_at", "note", "updated_at"])
    if audit_entries:
        audit.record_changes_bulk(audit_entries, actor=actor)
    if applied_any:
        complete_session(session, actor=actor)

    results = []
    for item, record in staged:
        if record is not None:
            item["status"] = record.status
            item["version"] = attendance_version(record)
        results.append(item)
    return results
