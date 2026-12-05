"""Who a user id is, for display (M36 design D5, D7).

`GET /v1/people` answers with a person's or a service's current name and the email they were
invited with. Names are display only: nothing that decides anything reads them, and the user id
stays the record. Two backends:
- `PostgresPeople` (in `gawe.db.people_store`) reads `users`, whichever way people sign in;
- `PeopleDirectory` holds what the token file says, for token mode on the memory store.

Every name is checked again on the way out (`gawe.auth.names`), so a name that breaks the rule
comes back as None and the UI falls back to the email or the id.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from gawe.auth.names import display_name

MAX_LOOKUP = 100
PERSON = "person"
SERVICE = "service"


@dataclass(frozen=True)
class Person:
    user_id: str
    kind: str  # "person" or "service"
    name: str | None
    email: str | None


class People(Protocol):
    def lookup(self, tenant_id: str, user_ids: Sequence[str]) -> list[Person]:
        """The users among `user_ids` that belong to `tenant_id`, in the order asked, each once.
        An unknown id and an id from another tenant are both left out."""
        ...


class NoPeople:
    """Knows nobody: every id is shown as itself."""

    def lookup(self, tenant_id: str, user_ids: Sequence[str]) -> list[Person]:
        return []


class PeopleDirectory:
    """A fixed list of people, keyed by (tenant, user)."""

    def __init__(self, people: Mapping[tuple[str, str], Person]) -> None:
        self._people = dict(people)

    def lookup(self, tenant_id: str, user_ids: Sequence[str]) -> list[Person]:
        found = (self._people.get((tenant_id, user_id)) for user_id in _once(user_ids))
        return [shown(p) for p in found if p is not None]


def shown(person: Person) -> Person:
    """The person as the API returns them: a name the rule refuses becomes None."""
    name = display_name(person.name) if person.name is not None else None
    return Person(person.user_id, person.kind, name, person.email)


def _once(user_ids: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(user_ids))
