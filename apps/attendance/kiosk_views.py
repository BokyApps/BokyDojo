"""The check-in screen — TODO 1.7, decision D1.

One screen. A grid of faces for the class the instructor is already looking at;
tap yours, it goes green, the queue moves on. Nothing else is reachable until the
instructor types their password.

⚠ **Every mark goes through ``mark_attendance``**, like the roster, the offline
sync endpoint and the importer. Four paths, one service, or they drift.

⚠ **The grid shows a first name and a face and nothing else.** No surname, no
date of birth, no rank, no alerts. It is on a screen a queue of children and
whichever parents are standing behind them can all read.
"""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth import authenticate
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.core import audit
from apps.core.models import Document
from apps.core.throttle import (
    LOGIN_POLICY,
    Throttled,
    enforce,
    register_failure,
    register_success,
)
from apps.identity.models import (
    ConsentRecord,
    Dojo,
    Enrollment,
    GovernanceModel,
    Person,
    StudentProfile,
)
from apps.identity.permissions import Action, PermissionDenied, can, require
from apps.identity.qr import svg_for
from apps.identity.visibility import is_org_scoped_only
from apps.scheduling.models import ClassSession

from . import kiosk
from .models import AttendanceRecord
from .services import complete_session, mark_attendance, session_roster

#: Throttle scope for the "let me out" password.
KIOSK_EXIT_SCOPE = "kiosk-exit"


def _governance(session: ClassSession) -> str:
    return session.dojo.organization.governance_model or GovernanceModel.CENTRAL


def _get_session(actor, session_id) -> ClassSession:
    return get_object_or_404(
        ClassSession.objects.for_actor(actor).select_related(
            "dojo", "dojo__organization", "template"
        ),
        pk=session_id,
    )


def _locked_session(request) -> ClassSession:
    """Return the class currently protected by the hand-around lock."""
    session_id = kiosk.locked_session_id(request)
    if not session_id:
        # A printed card is only meaningful while the instructor is running
        # check-in. Do not reveal whether a person id belongs to this tenant.
        raise Http404
    session = _get_session(request.actor, session_id)
    require(
        request.actor,
        Action.ATTENDANCE_RECORD,
        session,
        governance_model=_governance(session),
    )
    return session


def _roster_entry(session, actor, person_id):
    entry = next(
        (
            entry
            for entry in session_roster(session=session, actor=actor)
            if entry.student.pk == person_id
        ),
        None,
    )
    if entry is None:
        # A card from another dojo or tenant is indistinguishable from a card
        # that is not in this class. Keep both cases a quiet 404.
        raise Http404
    return entry


DEFERRED_ENCRYPTED_STUDENT_FIELDS = (
    "hold_reason",
    "medical_notes",
    "allergies",
    "conditions",
    "medications",
    "doctor_contact",
)


@login_required
@never_cache
@require_GET
def student_qr_cards_view(request) -> HttpResponse:
    """Print first-name-only QR cards for students in the actor's scope."""
    actor = request.actor
    dojos = Dojo.objects.for_actor(actor).select_related("organization").order_by("pk")
    dojo = next(
        (
            dojo
            for dojo in dojos
            if can(
                actor,
                Action.ATTENDANCE_RECORD,
                dojo,
                governance_model=dojo.organization.governance_model or GovernanceModel.CENTRAL,
            )
        ),
        None,
    )
    if dojo is None:
        raise PermissionDenied(action=Action.ATTENDANCE_RECORD, actor=actor)
    require(
        actor,
        Action.ATTENDANCE_RECORD,
        dojo,
        governance_model=dojo.organization.governance_model or GovernanceModel.CENTRAL,
    )

    cards = []
    profiles = (
        StudentProfile.objects.for_actor(actor)
        .select_related("person", "person__organization", "home_dojo")
        .defer(*DEFERRED_ENCRYPTED_STUDENT_FIELDS)
        .order_by("person__family_name", "person__given_name")
    )
    for profile in profiles:
        governance = profile.person.organization.governance_model or GovernanceModel.CENTRAL
        require(actor, Action.PERSON_VIEW, profile, governance_model=governance)
        scan_url = request.build_absolute_uri(reverse("kiosk-scan", args=[profile.person_id]))
        cards.append(
            {
                "name": profile.person.display_name,
                "dojo": profile.home_dojo.name if profile.home_dojo else "",
                "qr_svg": svg_for(scan_url, scale=4),
            }
        )

    audit.record(
        "export",
        actor=actor,
        subject_type="student_qr_cards",
        subject_id=str(actor.organization_id),
        note=f"{len(cards)} card(s)",
        strict=True,
    )
    return render(request, "attendance/qr_cards.html", {"cards": cards})


@login_required
@never_cache
@require_GET
def kiosk_scan_view(request, person_id) -> HttpResponse:
    """Show a confirmation page for a card scanned during check-in."""
    session = _locked_session(request)
    entry = _roster_entry(session, request.actor, person_id)
    return render(
        request,
        "attendance/kiosk_scan.html",
        {
            "session": session,
            "student": entry.student,
            "already_marked": entry.record is not None,
            "already_checked_in": entry.record is not None
            and entry.record.status in AttendanceRecord.ATTENDED_STATUSES,
        },
    )


@login_required
@require_POST
def kiosk_scan_confirm_view(request, person_id) -> HttpResponse:
    """Record a scanned card after the instructor confirms it."""
    session = _locked_session(request)
    entry = _roster_entry(session, request.actor, person_id)
    mark_attendance(
        session=session,
        student=entry.student,
        status=AttendanceRecord.Status.PRESENT,
        actor=request.actor,
        method=AttendanceRecord.Method.KIOSK_QR,
    )
    complete_session(session, actor=request.actor)
    messages.success(
        request,
        _("%(name)s is checked in.") % {"name": entry.student.display_name},
    )
    return redirect("kiosk", session_id=session.pk)


def _tiles(session, actor):
    """One tile per student: first name, and a photo where consent allows.

    ⚠ A student without current photo consent gets a name tile in the same grid
    rather than a separate search mode. `1.7.9` asks for a fallback; a tile that
    looks slightly different is a smaller, calmer answer than a second screen,
    and it keeps the queue moving in one place. Nobody has to be told why their
    face is missing in front of the line.
    """
    entries = session_roster(session=session, actor=actor)
    if not entries:
        return []

    person_ids = [entry.student.pk for entry in entries]
    profiles_by_person = {
        profile.person_id: profile
        for profile in StudentProfile.objects.for_actor(actor)
        .filter(person_id__in=person_ids)
        .select_related("person", "person__organization")
        .defer(*DEFERRED_ENCRYPTED_STUDENT_FIELDS)
    }

    eligible_profiles: dict[uuid.UUID, tuple[StudentProfile, str]] = {}
    for person_id, profile in profiles_by_person.items():
        governance = profile.person.organization.governance_model or GovernanceModel.CENTRAL
        if governance == GovernanceModel.FEDERATED and is_org_scoped_only(actor):
            continue
        if not can(actor, Action.PERSON_VIEW, profile, governance_model=governance):
            continue
        eligible_profiles[person_id] = (profile, governance)

    photo_person_ids: set[uuid.UUID] = set()
    if eligible_profiles:
        from apps.core.cache_utils import get_active_policies

        org_id = session.dojo.organization_id
        policy = get_active_policies(org_id).get(ConsentRecord.Type.PHOTO)
        if policy is not None:
            latest_granted: dict[uuid.UUID, bool] = {}
            for person_id, granted in (
                ConsentRecord.objects.for_organization(org_id)
                .filter(
                    person_id__in=eligible_profiles.keys(),
                    consent_type=ConsentRecord.Type.PHOTO,
                    version=policy.version,
                )
                .order_by("person_id", "-granted_at", "-created_at")
                .values_list("person_id", "granted")
            ):
                if person_id not in latest_granted:
                    latest_granted[person_id] = granted
            consented_ids = [pid for pid, granted in latest_granted.items() if granted]
            if consented_ids:
                latest_photo_sensitive: dict[uuid.UUID, bool] = {}
                for subject_person_id, is_sensitive in (
                    Document.objects.for_organization(org_id)
                    .filter(
                        subject_person_id__in=consented_ids,
                        kind=Document.Kind.PHOTO,
                    )
                    .order_by("subject_person_id", "-created_at")
                    .values_list("subject_person_id", "is_sensitive")
                ):
                    if subject_person_id not in latest_photo_sensitive:
                        latest_photo_sensitive[subject_person_id] = is_sensitive
                for pid, is_sensitive in latest_photo_sensitive.items():
                    profile, governance = eligible_profiles[pid]
                    if not is_sensitive or can(
                        actor, Action.MEDICAL_VIEW, profile, governance_model=governance
                    ):
                        photo_person_ids.add(pid)

    tiles = []
    for entry in entries:
        record = entry.record
        tiles.append(
            {
                "student_id": str(entry.student.pk),
                # ⚠ First name only. See the module docstring.
                "name": entry.student.preferred_name or entry.student.given_name,
                "has_photo": entry.student.pk in photo_person_ids,
                "checked_in": record is not None
                and record.status in AttendanceRecord.ATTENDED_STATUSES,
                "marked": record is not None,
            }
        )
    return tiles


@login_required
@require_http_methods(["GET", "POST"])
def kiosk_view(request, session_id) -> HttpResponse:
    """Open, or continue, check-in for one class."""
    actor = request.actor
    session = _get_session(actor, session_id)
    require(actor, Action.ATTENDANCE_RECORD, session, governance_model=_governance(session))

    if request.method == "POST":
        # Entering is a POST so it cannot be reached by a stray link or a
        # prefetch, and so the lock is never applied by a GET somebody bookmarked.
        kiosk.start(request, session.pk)
        return redirect("kiosk", session_id=session.pk)

    locked = kiosk.locked_session_id(request)
    if locked and locked != str(session.pk):
        # Locked to a different class — send them back to the one in progress
        # rather than quietly switching, which would abandon a queue mid-line.
        return redirect("kiosk", session_id=locked)

    return render(
        request,
        "attendance/kiosk.html",
        {
            "session": session,
            "tiles": _tiles(session, actor),
            "locked": bool(locked),
        },
    )


@login_required
@require_POST
def kiosk_mark_view(request, session_id) -> JsonResponse:
    """Mark one student present. Called by a tap on the grid."""
    actor = request.actor
    session = _get_session(actor, session_id)
    require(actor, Action.ATTENDANCE_RECORD, session, governance_model=_governance(session))

    raw = request.POST.get("student_id", "")
    try:
        student_id = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return JsonResponse({"error": "invalid_student"}, status=400)

    student = (
        Person.objects.for_actor(actor)
        .filter(pk=student_id)
        .filter(
            Q(
                enrollments__dojo=session.dojo,
                enrollments__ended_on__isnull=True,
                enrollments__status=Enrollment.Status.ACTIVE,
            )
            | Q(attendance_records__session=session)
        )
        .distinct()
        .first()
    )
    if student is None:
        # ⚠ Only students on this session's roster. The posted id is client data,
        # and without this the screen becomes a way to mark anyone in the org.
        return JsonResponse({"error": "not_on_roster"}, status=404)

    status = request.POST.get("status") or AttendanceRecord.Status.PRESENT
    if status not in {AttendanceRecord.Status.PRESENT, AttendanceRecord.Status.ABSENT}:
        return JsonResponse({"error": "invalid_status"}, status=400)

    record, _created = mark_attendance(
        session=session,
        student=student,
        status=status,
        actor=actor,
        method=AttendanceRecord.Method.SELF,
        client_generated_id=request.POST.get("client_generated_id", "")[:64],
    )
    # ⚠ A class checked in entirely on the door is still a class that was
    # taught. Without this it stays SCHEDULED for ever and 1.9.3 never drafts a
    # timesheet line for whoever ran it.
    complete_session(session, actor=actor)

    return JsonResponse(
        {
            "student_id": str(student.pk),
            "status": record.status,
            "checked_in": record.status in AttendanceRecord.ATTENDED_STATUSES,
        }
    )


@login_required
@require_POST
def kiosk_exit_view(request, session_id) -> HttpResponse:
    """Leave check-in. Requires the instructor's password.

    ⚠ The friction is the feature. The device may be in a student's hands, so
    "are you the instructor" cannot be answered by the session — it is the
    session that is being protected. One password entry at the end of the line is
    the whole cost.
    """
    actor = request.actor
    session = _get_session(actor, session_id)

    # ⚠ The same policy as signing in, and for the same reason: an unattended
    # phone showing a password box is exactly where somebody sits and guesses.
    identifier = request.user.email
    try:
        enforce(KIOSK_EXIT_SCOPE, identifier, LOGIN_POLICY)
    except Throttled as exc:
        messages.error(
            request,
            _("Too many attempts. Try again in %(seconds)s seconds.")
            % {"seconds": exc.state.retry_after},
        )
        return redirect("kiosk", session_id=session.pk)

    password = request.POST.get("password", "")
    if not password or authenticate(request, email=identifier, password=password) is None:
        register_failure(KIOSK_EXIT_SCOPE, identifier, LOGIN_POLICY)
        messages.error(request, _("That password is not right."))
        return redirect("kiosk", session_id=session.pk)

    register_success(KIOSK_EXIT_SCOPE, identifier)
    kiosk.stop(request)
    return redirect("roster", session_id=session.pk)
