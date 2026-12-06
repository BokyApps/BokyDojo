"""Organisation settings, and the screens for adding what a dojo is made of.

Until now everything could be *read* and almost nothing *created* — the roll, the
timetable and the reports all assumed somebody else had put the data there, which
in practice meant the Django admin or the seed. These are the four gaps that
stopped a real dojo setting itself up: styles, dojos, students, instructors.

⚠ Styles are the spine. A dojo teaches styles; enrolling a student there gives
them a track per style; a track is what carries a rank. Get the styles wrong and
every grade in the organisation hangs off the wrong thing, which is why the
settings screen is the first stop and why an unranked style is a first-class
choice rather than an afterthought.
"""

from __future__ import annotations

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST

from apps.core import audit
from apps.core.relations import scoped_m2m_ids_bulk, set_scoped_m2m
from apps.identity.enrolment import enrol_student
from apps.identity.models import (
    Dojo,
    Enrollment,
    GovernanceModel,
    InstructorAssignment,
    Organization,
    Person,
    Role,
    RoleAssignment,
    ScopeType,
    StudentProfile,
    User,
)
from apps.identity.org_forms import DojoForm, StudentForm
from apps.identity.permissions import ROLE_ACTIONS, Action, PermissionDenied, require
from apps.ranks.models import RankLadder, Style
from apps.staffing.models import InstructorProfile


def _holds_anywhere(actor, action: str) -> bool:
    return any(action in ROLE_ACTIONS.get(role, set()) for role, _scope, _dojo in actor.roles)


def _organization(actor) -> Organization:
    # Organization is the tenant root and carries no scoping of its own; the id
    # comes from the actor, never from the request.
    return get_object_or_404(Organization, pk=actor.organization_id)


def _require_org_edit(actor, organization) -> None:
    require(actor, Action.ORG_EDIT, organization, governance_model=GovernanceModel.CENTRAL)


def _governance(dojo) -> str:
    return dojo.organization.governance_model or GovernanceModel.CENTRAL


# -- organisation settings ----------------------------------------------------


@login_required
@require_http_methods(["GET"])
def organization_settings_view(request) -> HttpResponse:
    """Styles, dojos and staff — three sections, each with its own add button.

    ⚠ Read-only. Adding anything happens on its own screen, so the three sections
    behave identically; the style section used to carry an inline form and the
    other two a link, which is the sort of inconsistency that makes people hunt
    for the button that is not there.
    """
    actor = request.actor
    organization = _organization(actor)
    _require_org_edit(actor, organization)

    styles = list(Style.objects.for_actor(actor).order_by("name"))
    ladders = RankLadder.objects.for_actor(actor).select_related("style")
    ladders_by_style: dict = {}
    for ladder in ladders:
        ladders_by_style.setdefault(ladder.style_id, []).append(ladder)

    dojos = list(Dojo.objects.for_actor(actor).order_by("name"))
    by_id = {style.pk: style for style in styles}
    style_ids_by_dojo = scoped_m2m_ids_bulk(dojos, "styles")
    dojo_styles: dict = {
        dojo.pk: [
            by_id[style_id] for style_id in style_ids_by_dojo.get(dojo.pk, ()) if style_id in by_id
        ]
        for dojo in dojos
    }

    return render(
        request,
        "identity/org_settings.html",
        {
            "organization": organization,
            # ⚠ Everybody, not the first eight. This is the only place staff
            # are listed now — the separate staff page it used to overflow into
            # is gone, and a silent truncation here would simply hide people.
            "staff": _role_rows(actor),
            "may_assign_roles": _holds_anywhere(actor, Action.ROLE_ASSIGN),
            "may_delete_people": _holds_anywhere(actor, Action.PERSON_DELETE),
            "styles": [
                {
                    "style": style,
                    "ladders": ladders_by_style.get(style.pk, []),
                    "dojo_count": sum(1 for entries in dojo_styles.values() if style in entries),
                }
                for style in styles
            ],
            "dojos": [{"dojo": dojo, "styles": dojo_styles.get(dojo.pk, [])} for dojo in dojos],
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def style_create_view(request) -> HttpResponse:
    """Add a style, and optionally its first set of belts, in one screen."""
    from apps.identity.org_forms import StyleCreateForm
    from apps.ranks.models import Rank, RankLadder

    actor = request.actor
    organization = _organization(actor)
    _require_org_edit(actor, organization)

    form = StyleCreateForm(request.POST or None, actor=actor, organization=organization)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            style = form.save(commit=False)
            style.organization = organization
            style.save()
            audit.record_change("create", style, actor=actor)

            belts = form.cleaned_data["belts"]
            if belts and style.is_ranked:
                ladder = RankLadder.objects.for_actor(actor).create(
                    style=style,
                    dojo=form.cleaned_data["dojo"],
                    applies_to=form.cleaned_data["applies_to"] or RankLadder.AppliesTo.ALL,
                    name=_("%(style)s belts") % {"style": style.name},
                )
                # Lowest grade first, in the order they were typed — the order is
                # the whole meaning of a ladder and must not be re-sorted.
                for order, name in enumerate(belts, start=1):
                    Rank.objects.for_actor(actor).create(ladder=ladder, name=name, order=order)
                audit.record_change("create", ladder, actor=actor)
        messages.success(
            request,
            _("Added %(name)s with %(count)s belt(s).")
            % {"name": style.name, "count": len(form.cleaned_data["belts"])}
            if form.cleaned_data["belts"]
            else _("Added %(name)s.") % {"name": style.name},
        )
        return redirect("style-detail", style_id=style.pk)

    return render(request, "identity/style_form.html", {"form": form})


@login_required
@require_http_methods(["POST"])
def style_toggle_ranked_view(request, style_id) -> HttpResponse:
    """Flip a style between ranked and unranked.

    ⚠ Refused once the style has ladders. Turning a graded art unranked would
    orphan every ladder and leave existing rank awards pointing at a style that
    claims not to grade — a contradiction nothing downstream could resolve.
    """
    actor = request.actor
    organization = _organization(actor)
    _require_org_edit(actor, organization)
    style = get_object_or_404(Style.objects.for_actor(actor), pk=style_id)

    has_ladders = RankLadder.objects.for_actor(actor).filter(style=style).exists()
    if style.is_ranked and has_ladders:
        messages.error(
            request,
            _(
                "%(name)s has rank ladders, so it cannot be marked unranked. "
                "Remove the ladders first if it really does not grade."
            )
            % {"name": style.name},
        )
        return redirect("org-settings")

    style.is_ranked = not style.is_ranked
    style.save(update_fields=["is_ranked", "updated_at"])
    audit.record_change("update", style, actor=actor)
    messages.success(
        request,
        _("%(name)s now %(state)s ranks.")
        % {"name": style.name, "state": _("uses") if style.is_ranked else _("does not use")},
    )
    return redirect("org-settings")


# -- dojos --------------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def dojo_create_view(request) -> HttpResponse:
    actor = request.actor
    organization = _organization(actor)
    if not _holds_anywhere(actor, Action.DOJO_CREATE):
        raise PermissionDenied(action=Action.DOJO_CREATE, actor=actor)

    form = DojoForm(request.POST or None, actor=actor, organization=organization)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            dojo = form.save(commit=False)
            dojo.organization = organization
            dojo.save()
            # ⚠ Not form.save_m2m(): it calls .set(), which reads through the
            # target's scoped manager and refuses without an actor. See
            # apps/core/relations.py.
            set_scoped_m2m(
                dojo, "styles", form.cleaned_data["styles"], organization_id=organization.pk
            )
            audit.record_change("create", dojo, actor=actor)
        messages.success(request, _("Created %(name)s.") % {"name": dojo.name})
        return redirect("dojo-edit", dojo_id=dojo.pk)

    return render(
        request,
        "identity/dojo_form.html",
        {"form": form, "is_new": True},
    )


@login_required
@require_http_methods(["GET", "POST"])
def dojo_edit_view(request, dojo_id) -> HttpResponse:
    actor = request.actor
    dojo = get_object_or_404(
        Dojo.objects.for_actor(actor).select_related("organization"), pk=dojo_id
    )
    require(actor, Action.DOJO_EDIT, dojo, governance_model=_governance(dojo))

    form = DojoForm(
        request.POST or None,
        instance=dojo,
        actor=actor,
        organization=dojo.organization,
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save(commit=False)
            dojo.save()
            set_scoped_m2m(
                dojo,
                "styles",
                form.cleaned_data["styles"],
                organization_id=dojo.organization_id,
            )
            audit.record_change("update", dojo, actor=actor)
            # ⚠ Styles may have been added, so everybody already enrolled here
            # needs the tracks they would have got had the style been set first.
            # Without this, adding boxing to a dojo silently applies only to
            # members who join afterwards.
            from apps.ranks.enrolment_tracks import sync_tracks_for_enrolment

            added = 0
            for enrollment in Enrollment.objects.for_actor(actor).filter(
                dojo=dojo, ended_on__isnull=True
            ):
                added += len(sync_tracks_for_enrolment(enrollment, actor=actor))
        messages.success(
            request,
            _("Saved. %(count)s existing member(s) gained a style track.") % {"count": added}
            if added
            else _("Saved."),
        )
        return redirect("dojo-edit", dojo_id=dojo.pk)

    from apps.scheduling.schedule_views import schedule_rows

    return render(
        request,
        "identity/dojo_form.html",
        {
            "form": form,
            "dojo": dojo,
            "is_new": False,
            # The dojo's own timetable, edited from this page — plan §1.4.
            "schedule": schedule_rows(dojo=dojo, actor=actor),
        },
    )


# -- people -------------------------------------------------------------------


@login_required
@require_http_methods(["GET", "POST"])
def student_create_view(request) -> HttpResponse:
    """Add somebody to the roll — the gap that made the app read-only."""
    actor = request.actor
    if not _holds_anywhere(actor, Action.PERSON_CREATE):
        raise PermissionDenied(action=Action.PERSON_CREATE, actor=actor)

    form = StudentForm(request.POST or None, actor=actor)
    if request.method == "POST" and form.is_valid():
        dojo = form.cleaned_data["dojo"]
        require(actor, Action.PERSON_CREATE, dojo, governance_model=_governance(dojo))
        with transaction.atomic():
            person = Person(
                organization_id=actor.organization_id,
                given_name=form.cleaned_data["given_name"],
                family_name=form.cleaned_data["family_name"],
                date_of_birth=form.cleaned_data["date_of_birth"],
                email=form.cleaned_data["email"],
                phone=form.cleaned_data["phone"],
            )
            person.save()
            StudentProfile.objects.for_actor(actor).create(
                person=person,
                status=StudentProfile.Status.ACTIVE,
                home_dojo=dojo,
                joined_on=form.cleaned_data["started_on"],
            )
            audit.record_change("create", person, actor=actor)
            # Goes through the canonical service, so the style tracks for this
            # dojo's arts are created by the same code path as every other
            # enrolment.
            enrol_student(
                student=person,
                dojo=dojo,
                started_on=form.cleaned_data["started_on"],
                actor=actor,
            )
        messages.success(request, _("Added %(name)s.") % {"name": person.full_name})
        return redirect("student-detail", person_id=person.pk)

    return render(request, "identity/student_form.html", {"form": form})


def _role_rows(actor):
    """Everybody who holds — or has held — a staff role in this organisation.

    ⚠ Revoked assignments are counted when deciding *who* to list, and ignored
    when deciding *what they can do*. Take somebody's last role away and they
    used to disappear from this page altogether: still in the database, still
    able to be looked up by anyone who knew the URL, but with no route back to
    grant them another role or remove them properly. Revoking a role is not
    deleting a person, and the screen should not blur the two.

    ⚠ Removed people are excluded, but not by anything written here — see
    LivePersonManager. This query used to show them and 404 on the click,
    because Person's own manager had already stopped returning them.
    """
    from apps.identity.org_forms import STAFF_ROLES

    assignments = (
        RoleAssignment.objects.for_actor(actor)
        .filter(role__in=STAFF_ROLES)
        .select_related("person", "dojo")
        .order_by("person__family_name", "person__given_name")
    )
    people: dict = {}
    for assignment in assignments:
        entry = people.setdefault(assignment.person_id, {"person": assignment.person, "roles": []})
        if assignment.revoked_at is None:
            entry["roles"].append(assignment)
    return list(people.values())


@login_required
@require_http_methods(["GET", "POST"])
def staff_create_view(request) -> HttpResponse:
    """Add a staff member with one or more roles.

    ⚠ Replaces the old instructor-only screen. A person holds a *set* of roles —
    an organisation administrator who also teaches Tuesdays is ordinary — and the
    permission layer always modelled it that way; only this form did not.
    """
    from apps.identity.org_forms import TEACHING_ROLES, StaffForm

    actor = request.actor
    if not _holds_anywhere(actor, Action.ROLE_ASSIGN):
        raise PermissionDenied(action=Action.ROLE_ASSIGN, actor=actor)

    form = StaffForm(request.POST or None, actor=actor)
    if request.method == "POST" and form.is_valid():
        roles = form.cleaned_data["roles"]
        scope_is_org = form.cleaned_data["scope"] == "org"
        dojo = form.cleaned_data["dojo"]
        if dojo is not None:
            require(actor, Action.ROLE_ASSIGN, dojo, governance_model=_governance(dojo))

        with transaction.atomic():
            person = Person(
                organization_id=actor.organization_id,
                given_name=form.cleaned_data["given_name"],
                family_name=form.cleaned_data["family_name"],
                email=form.cleaned_data["email"],
            )
            person.save()

            for role in roles:
                # ⚠ ORG_ADMIN is always organisation-scoped; a dojo-scoped one
                # would hold none of the powers the role implies, because can()
                # only grants a dojo-scoped role over that dojo's own objects.
                as_org = scope_is_org or role == Role.ORG_ADMIN
                RoleAssignment.objects.for_actor(actor).create(
                    organization_id=actor.organization_id,
                    person=person,
                    role=role,
                    scope_type=ScopeType.ORG if as_org else ScopeType.DOJO,
                    dojo=None if as_org else dojo,
                )

            if any(role in TEACHING_ROLES for role in roles):
                # ⚠ Both records, as before. RoleAssignment is what the
                # permission layer reads; InstructorAssignment is what the
                # substitution check reads, and without it every attempt to put
                # them on a class is refused.
                InstructorAssignment.objects.for_actor(actor).create(
                    dojo=dojo,
                    person=person,
                    is_head_instructor=form.cleaned_data["is_head_instructor"],
                    started_on=datetime.date.today(),
                )
                profile = InstructorProfile.objects.for_actor(actor).create(
                    person=person,
                    pay_type=form.cleaned_data["pay_type"],
                    pay_rate_minor_units=int((form.cleaned_data["pay_rate"] or 0) * 100),
                    pay_currency=dojo.currency,
                )
                set_scoped_m2m(
                    profile,
                    "styles",
                    form.cleaned_data["styles"],
                    organization_id=actor.organization_id,
                )

            # ⚠ No password is set. The creator must not choose one on somebody
            # else's behalf — they would know it, and the first thing the new
            # person does is not change it. An unusable password plus the
            # existing single-use reset flow (0.6.6) is the safe route in.
            user = User.objects.create_user(
                email=form.cleaned_data["email"], password=None, person=person
            )
            user.set_unusable_password()
            user.save(update_fields=["password"])
            audit.record_change("create", person, actor=actor)

        messages.success(
            request,
            _(
                "Added %(name)s with %(count)s role(s). They cannot sign in until "
                "they set a password — send them the 'forgot password' link."
            )
            % {"name": person.full_name, "count": len(roles)},
        )
        return redirect("person-detail", person_id=person.pk)

    return render(request, "identity/staff_form.html", {"form": form})


@login_required
@require_POST
def role_grant_view(request, person_id) -> HttpResponse:
    """Grant another role to somebody who already exists.

    ⚠ This is what makes it RBAC rather than a job title. Without it an existing
    instructor could never become an administrator without being created again
    as a second person.

    POST only, and it lands back on the person's own page. It used to be a
    screen of its own, which meant a second place a person could be looked at
    and a second, slightly different set of things offered there.
    """
    from apps.identity.org_forms import RoleGrantForm
    from apps.identity.profiles import person_page_context

    actor = request.actor
    if not _holds_anywhere(actor, Action.ROLE_ASSIGN):
        raise PermissionDenied(action=Action.ROLE_ASSIGN, actor=actor)
    person = get_object_or_404(Person.objects.for_actor(actor), pk=person_id)

    form = RoleGrantForm(request.POST, actor=actor)
    if not form.is_valid():
        context = person_page_context(person=person, actor=actor)
        context["role_form"] = form
        return render(request, "identity/person_detail.html", context)

    role = form.cleaned_data["role"]
    as_org = form.cleaned_data["scope"] == "org" or role == Role.ORG_ADMIN
    dojo = form.cleaned_data["dojo"]
    if dojo is not None:
        require(actor, Action.ROLE_ASSIGN, dojo, governance_model=_governance(dojo))

    existing = (
        RoleAssignment.objects.for_actor(actor)
        .filter(
            person=person,
            role=role,
            scope_type=ScopeType.ORG if as_org else ScopeType.DOJO,
            dojo=None if as_org else dojo,
        )
        .first()
    )
    if existing is not None and existing.revoked_at is None:
        messages.error(request, _("They already hold that role."))
    elif existing is not None:
        # ⚠ Un-revoke rather than create a second row: the table is unique on
        # (person, role, scope, dojo), so a second insert would fail.
        existing.revoked_at = None
        existing.save(update_fields=["revoked_at", "updated_at"])
        audit.record_change("update", existing, actor=actor)
        messages.success(request, _("Restored that role."))
    else:
        assignment = RoleAssignment.objects.for_actor(actor).create(
            organization_id=actor.organization_id,
            person=person,
            role=role,
            scope_type=ScopeType.ORG if as_org else ScopeType.DOJO,
            dojo=None if as_org else dojo,
        )
        audit.record_change("create", assignment, actor=actor)
        messages.success(request, _("Role added."))
    return redirect("person-detail", person_id=person.pk)


@login_required
@require_POST
def temporary_password_view(request, person_id) -> HttpResponse:
    """Issue a temporary password for somebody — TODO 0.6.8.

    ⚠ Restricted to ``ORG_EDIT``, which only an organisation administrator holds.
    That is deliberately narrower than ``ROLE_ASSIGN`` — which dojo
    administrators also have — because this is an account-takeover primitive:
    whoever uses it can sign in as the person it is used on.

    ⚠ The password is rendered straight into this response and nowhere else. Not
    a message, which would put it in the session store; not a redirect, which
    would have to carry it in a query string and into the server log.
    """
    from apps.identity.passwords import describe_handover, set_temporary_password

    actor = request.actor
    organization = _organization(actor)
    _require_org_edit(actor, organization)

    person = get_object_or_404(Person.objects.for_actor(actor), pk=person_id)
    user = User.objects.filter(person=person).first()
    if user is None:
        messages.error(request, _("%(name)s has no sign-in.") % {"name": person.full_name})
        return redirect("person-detail", person_id=person.pk)

    # ⚠ Not on yourself. Somebody resetting their own password should use the
    # ordinary change screen; doing it here would drop them into the forced
    # change loop for no reason, and it muddies what the audit entry means.
    if user.person_id == actor.person_id:
        messages.error(
            request,
            _("Use the password screen to change your own password."),
        )
        return redirect("person-detail", person_id=person.pk)

    password = set_temporary_password(user=user, actor=actor)

    from apps.identity.profiles import person_page_context

    context = person_page_context(person=person, actor=actor)
    context["temporary_password"] = password
    context["handover_note"] = describe_handover()
    return render(request, "identity/person_detail.html", context)


@login_required
@require_POST
def role_revoke_view(request, person_id, assignment_id) -> HttpResponse:
    """Take a role away.

    ⚠ Revoked, not deleted. Everything that reads roles filters on
    ``revoked_at__isnull=True``, and who held what and until when is exactly the
    question an investigation asks months later.
    """
    actor = request.actor
    if not _holds_anywhere(actor, Action.ROLE_ASSIGN):
        raise PermissionDenied(action=Action.ROLE_ASSIGN, actor=actor)
    person = get_object_or_404(Person.objects.for_actor(actor), pk=person_id)
    assignment = get_object_or_404(
        RoleAssignment.objects.for_actor(actor).filter(person=person, revoked_at__isnull=True),
        pk=assignment_id,
    )

    # ⚠ Nobody may remove their own last administrator role, and no organisation
    # may be left without one. Either is a locked-out tenant needing database
    # access to recover.
    if assignment.role == Role.ORG_ADMIN:
        remaining = (
            RoleAssignment.objects.for_actor(actor)
            .filter(role=Role.ORG_ADMIN, revoked_at__isnull=True)
            .exclude(pk=assignment.pk)
            .count()
        )
        if remaining == 0:
            messages.error(
                request,
                _("This is the last organisation administrator. Add another first."),
            )
            return redirect("person-detail", person_id=person.pk)

    assignment.revoked_at = timezone.now()
    assignment.save(update_fields=["revoked_at", "updated_at"])
    audit.record_change("update", assignment, actor=actor)
    messages.success(request, _("Role revoked."))
    return redirect("person-detail", person_id=person.pk)


@login_required
@require_POST
def person_reset_mfa_view(request, person_id) -> HttpResponse:
    """Reset a staff member's two-step verification after a lost device."""
    from apps.identity.mfa import disable_credential
    from apps.identity.profiles import administers_person, is_self

    actor = request.actor
    if not _holds_anywhere(actor, Action.ROLE_ASSIGN):
        raise PermissionDenied(action=Action.ROLE_ASSIGN, actor=actor)
    person = get_object_or_404(Person.objects.for_actor(actor), pk=person_id)
    if is_self(actor, person):
        messages.error(
            request,
            _("Use your Security page to turn off your own two-step verification."),
        )
        return redirect("person-detail", person_id=person.pk)
    if not administers_person(actor, person):
        raise PermissionDenied(action=Action.ROLE_ASSIGN, actor=actor)

    user = User.objects.filter(person=person).first()
    if user is None or not disable_credential(user):
        messages.info(request, _("Two-step verification is not active on this account."))
        return redirect("person-detail", person_id=person.pk)

    audit.record(
        "mfa_reset",
        actor=actor,
        subject=person,
        organization_id=person.organization_id,
        ip_address=audit.client_ip(request),
        strict=True,
    )
    messages.success(
        request,
        _("Two-step verification has been reset for %(name)s.") % {"name": person.full_name},
    )
    return redirect("person-detail", person_id=person.pk)
