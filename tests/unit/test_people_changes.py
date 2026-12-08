"""M33: what a people change is, and the checks made when one is proposed (design D2-D5)."""

import pytest

from gawe.auth.people_changes import (
    ENGINE_ROLES,
    ChangeRequest,
    Member,
    PeopleChangeRefused,
    Proposal,
    has_governing_pair,
    known_roles,
    needs_approval,
    propose,
    run_id_for,
)

GRANTABLE = ENGINE_ROLES | {"legal_reviewer"}


def member(
    user_id: str,
    *roles: str,
    status: str = "active",
    kind: str = "person",
    linked: bool = True,
    revision: int = 3,
    email: str | None = None,
) -> Member:
    return Member(
        user_id=user_id,
        kind=kind,
        email=email if kind == "service" else (email or f"{user_id}@example.test"),
        display_name=None,
        status=status,
        linked=linked,
        roles=frozenset(roles),
        revision=revision,
    )


def tenant(*extra: Member) -> list[Member]:
    return [
        member("adm", "admin"),
        member("sec", "security_admin"),
        member("sec2", "security_admin"),
        member("tgt", "case_manager"),
        member("svc", "case_manager", kind="service"),
        *extra,
    ]


def refused(
    code: str, request: ChangeRequest, members: list[Member], proposer: str = "adm"
) -> None:
    with pytest.raises(PeopleChangeRefused) as caught:
        propose(request, proposer=proposer, members=members, grantable=GRANTABLE)
    assert caught.value.code == code


def ok(
    request: ChangeRequest, members: list[Member] | None = None, proposer: str | None = "adm"
) -> Proposal:
    return propose(request, proposer=proposer, members=members or tenant(), grantable=GRANTABLE)


# -- what needs a second person (D2) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "add", "needs"),
    [
        ("invite", (), True),
        ("enable", (), True),
        ("roles", ("legal_reviewer",), True),
        ("roles", (), False),
        ("disable", (), False),
    ],
)
def test_anything_that_adds_needs_approval(kind: str, add: tuple[str, ...], needs: bool) -> None:
    assert needs_approval(kind, add) is needs


def test_a_change_that_adds_and_removes_needs_approval() -> None:
    proposal = ok(ChangeRequest("roles", "tgt", add=("legal_reviewer",), remove=("case_manager",)))
    assert proposal.needs_approval
    assert proposal.add == ("legal_reviewer",) and proposal.remove == ("case_manager",)


def test_a_removal_only_change_applies_without_approval() -> None:
    assert not ok(ChangeRequest("roles", "tgt", remove=("case_manager",))).needs_approval
    assert not ok(ChangeRequest("disable", "tgt")).needs_approval


# -- known roles and the pair (D4) -----------------------------------------------------------


def test_known_roles_are_the_engines_and_what_the_apps_use() -> None:
    roles = known_roles(
        ["legal_reviewer", None, "Not A Role"], ["finance_approver"], ["records_clerk"]
    )
    assert roles == ENGINE_ROLES | {"legal_reviewer", "finance_approver", "records_clerk"}


def test_one_person_holding_both_roles_is_not_a_pair() -> None:
    assert not has_governing_pair([member("a", "admin", "security_admin")])
    assert has_governing_pair([member("a", "admin"), member("b", "security_admin")])


@pytest.mark.parametrize(
    "other",
    [
        member("b", "security_admin", status="disabled"),
        member("b", "security_admin", status="invited"),
        member("b", "security_admin", kind="service"),
    ],
)
def test_only_active_people_make_a_pair(other: Member) -> None:
    assert not has_governing_pair([member("a", "admin"), other])


def test_removing_the_last_other_security_admin_is_refused() -> None:
    members = [member("adm", "admin"), member("sec", "security_admin"), member("tgt")]
    refused("no_governing_pair", ChangeRequest("roles", "sec", remove=("security_admin",)), members)
    refused("no_governing_pair", ChangeRequest("disable", "adm"), members, proposer="tgt")


def test_a_tenant_without_a_pair_makes_no_change() -> None:
    members = [member("both", "admin", "security_admin"), member("tgt")]
    refused("no_governing_pair", ChangeRequest("disable", "tgt"), members, proposer="both")


def test_removing_one_of_two_security_admins_is_fine() -> None:
    assert ok(ChangeRequest("roles", "sec2", remove=("security_admin",))).remove == (
        "security_admin",
    )


def test_unknown_roles_cant_be_granted_but_can_be_removed() -> None:
    refused("unknown_role", ChangeRequest("roles", "tgt", add=("made_up",)), tenant())
    members = tenant(member("old", "retired_role"))
    assert ok(ChangeRequest("roles", "old", remove=("retired_role",)), members).remove == (
        "retired_role",
    )


def test_role_names_are_checked() -> None:
    refused("bad_role_name", ChangeRequest("roles", "tgt", add=("Admin; DROP",)), tenant())


# -- who (D3) and what ------------------------------------------------------------------------


def test_nobody_proposes_a_change_to_themselves() -> None:
    refused("self_change", ChangeRequest("roles", "adm", add=("legal_reviewer",)), tenant())


def test_an_operator_has_no_proposer() -> None:
    assert ok(ChangeRequest("roles", "adm", add=("legal_reviewer",)), proposer=None).add == (
        "legal_reviewer",
    )


def test_services_and_unknown_people_are_refused() -> None:
    refused("not_a_person", ChangeRequest("disable", "svc"), tenant())
    refused("unknown_person", ChangeRequest("disable", "nobody"), tenant())


@pytest.mark.parametrize(
    "request_",
    [
        ChangeRequest("disable", "tgt", add=("admin",)),
        ChangeRequest("roles", "tgt", email="x@example.test", add=("admin",)),
        ChangeRequest("invite", email="x@example.test", remove=("admin",)),
        ChangeRequest("roles", "tgt", add=("admin",), remove=("admin",)),
        ChangeRequest("invite", "tgt", email="x@example.test"),
    ],
)
def test_fields_that_dont_belong_to_the_kind_are_refused(request_: ChangeRequest) -> None:
    refused("bad_request", request_, tenant())


# -- invites (D5) ------------------------------------------------------------------------------


def test_a_new_invite_has_no_subject_and_no_base() -> None:
    proposal = ok(
        ChangeRequest(
            "invite", email="New@Example.test", display_name="  New   Person ", add=("admin",)
        )
    )
    assert proposal.subject is None and proposal.base_revision is None
    assert proposal.email == "New@Example.test" and proposal.display_name == "New Person"
    assert proposal.add == ("admin",) and proposal.needs_approval


def test_a_re_invite_is_bound_to_the_person() -> None:
    members = tenant(member("inv", status="invited", linked=False, revision=7))
    proposal = ok(ChangeRequest("invite", email="INV@example.test", add=("admin",)), members)
    assert proposal.subject == "inv" and proposal.base_revision == 7
    assert proposal.email == "inv@example.test"


@pytest.mark.parametrize(
    ("who", "code"),
    [
        (member("p", status="invited", linked=True), "already_linked"),
        (member("p", status="disabled", linked=False), "person_disabled"),
        (member("p", status="active", linked=False), "already_active"),
    ],
)
def test_who_cant_be_invited(who: Member, code: str) -> None:
    refused(code, ChangeRequest("invite", email="p@example.test"), tenant(who))


@pytest.mark.parametrize("email", ["no-at-sign", " a@b.test", "", "a@b.test "])
def test_invites_need_an_email(email: str) -> None:
    refused("bad_email", ChangeRequest("invite", email=email), tenant())


def test_invite_names_are_checked() -> None:
    refused(
        "bad_name", ChangeRequest("invite", email="n@example.test", display_name="a\tb"), tenant()
    )


# -- no-op changes (plan S3) -------------------------------------------------------------------


def test_what_is_already_so_is_dropped() -> None:
    proposal = ok(
        ChangeRequest("roles", "tgt", add=("case_manager", "legal_reviewer"), remove=("admin",))
    )
    assert proposal.add == ("legal_reviewer",) and proposal.remove == ()


@pytest.mark.parametrize(
    "request_",
    [
        ChangeRequest("roles", "tgt", add=("case_manager",)),
        ChangeRequest("roles", "tgt", remove=("admin",)),
        ChangeRequest("roles", "tgt"),
        ChangeRequest("enable", "tgt"),
    ],
)
def test_a_change_that_would_do_nothing_is_refused(request_: ChangeRequest) -> None:
    refused("no_change", request_, tenant())


def test_disabling_someone_disabled_and_re_inviting_unchanged_do_nothing() -> None:
    refused(
        "no_change", ChangeRequest("disable", "gone"), tenant(member("gone", status="disabled"))
    )
    members = tenant(member("inv", "case_manager", status="invited", linked=False))
    refused(
        "no_change",
        ChangeRequest("invite", email="inv@example.test", add=("case_manager",)),
        members,
    )


def test_roles_are_recorded_sorted_and_once() -> None:
    proposal = ok(ChangeRequest("roles", "tgt", add=("security_admin", "admin", "admin")))
    assert proposal.add == ("admin", "security_admin")


def test_a_change_s_run_id_follows_from_its_id() -> None:
    a, b = "6f1c0c1e-1111-4a5b-8c9d-0123456789ab", "6f1c0c1e-2222-4a5b-8c9d-0123456789ab"
    assert run_id_for(a) == run_id_for(a.upper()) != run_id_for(b)
