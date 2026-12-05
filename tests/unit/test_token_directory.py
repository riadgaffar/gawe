"""M36 D7: names and emails in the token file, keyed by (tenant, user)."""

import json
from pathlib import Path
from typing import Any

import pytest

from gawe.api.auth import TokenAuthenticator, hash_token, new_token
from gawe.api.people import Person


def entry(tenant: str, user: str, **fields: Any) -> dict[str, Any]:
    return {"sha256": hash_token(new_token()), "tenant_id": tenant, "user_id": user, **fields}


def load(tmp_path: Path, *entries: dict[str, Any]) -> TokenAuthenticator:
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"tokens": list(entries)}), encoding="utf-8")
    return TokenAuthenticator.from_file(path)


def test_names_and_emails_are_read_by_tenant_and_user(tmp_path: Path) -> None:
    auth = load(
        tmp_path,
        entry("t1", "u1", name="  Ann   Example ", email="ann@example.test"),
        entry("t2", "u1", name="Someone Else"),  # the same user id in another tenant
    )
    assert auth.people.lookup("t1", ["u1"]) == [
        Person("u1", "person", "Ann Example", "ann@example.test")
    ]
    assert auth.people.lookup("t2", ["u1"]) == [Person("u1", "person", "Someone Else", None)]


def test_an_entry_without_them_is_valid_and_shows_as_its_id(tmp_path: Path) -> None:
    auth = load(tmp_path, entry("t1", "u1", roles=["case_manager"]))
    assert auth.people.lookup("t1", ["u1"]) == [Person("u1", "person", None, None)]


def test_several_tokens_for_one_person_may_each_give_part(tmp_path: Path) -> None:
    auth = load(
        tmp_path,
        entry("t1", "u1", name="Ann Example"),
        entry("t1", "u1", email="ann@example.test"),
        entry("t1", "u1", name="Ann Example", email="ann@example.test"),
        entry("t1", "u1"),
    )
    assert auth.people.lookup("t1", ["u1"]) == [
        Person("u1", "person", "Ann Example", "ann@example.test")
    ]


@pytest.mark.parametrize(
    ("first", "second", "field"),
    [
        ({"name": "Ann"}, {"name": "Anne"}, "names"),
        ({"email": "a@x.test"}, {"email": "b@x.test"}, "emails"),
    ],
)
def test_two_entries_that_disagree_stop_loading(
    tmp_path: Path, first: dict[str, str], second: dict[str, str], field: str
) -> None:
    with pytest.raises(ValueError, match=f"two different {field}"):
        load(tmp_path, entry("t1", "u1", **first), entry("t1", "u1", **second))


@pytest.mark.parametrize("name", ["Ann‮X", "", "a" * 101, "Ann\nExample", 7])
def test_a_name_the_rule_refuses_stops_loading(tmp_path: Path, name: object) -> None:
    with pytest.raises(ValueError, match="a name that can't be used"):
        load(tmp_path, entry("t1", "u1", name=name))


@pytest.mark.parametrize("email", ["not-an-email", " ann@example.test", 7])
def test_an_email_that_isnt_one_stops_loading(tmp_path: Path, email: object) -> None:
    with pytest.raises(ValueError, match="an email that isn't one"):
        load(tmp_path, entry("t1", "u1", email=email))
