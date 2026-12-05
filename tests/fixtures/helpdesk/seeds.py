"""The fixture's tickets (M35, design D2): one base set, plus what each scenario adds.

Each scenario adds only the links, followers and states it needs, so every finding it pins has
exactly one cause. `T-200` exists in both tenants on purpose: identities are always
`(tenant, ticket)`, never the id alone.
"""

from dataclasses import replace

from tests.fixtures.helpdesk.system import Seed, SeedLink, SeedTicket

ACME, GLOBEX = "t-acme", "t-globex"
ALICE, BOB, CAROL = "alice@acme.example", "bob@acme.example", "carol@globex.example"

BASE: tuple[SeedTicket, ...] = (
    SeedTicket(
        ACME,
        "T-100",
        ALICE,
        "Laptop will not join the office VPN",
        "Since Monday the VPN client times out at the login step.",
        "My laptop can't connect to the VPN from the office. Please help.",
    ),
    SeedTicket(
        ACME,
        "T-101",
        ALICE,
        "VPN certificate renewal",
        "Renew the VPN client certificate on the laptop.",
        "Sub-task: renew my VPN certificate.",
    ),
    SeedTicket(
        ACME,
        "T-102",
        ALICE,
        "Earlier VPN issue on the same laptop",
        "Fixed last month by reinstalling the client.",
        "Same laptop, VPN problem, fixed last month.",
    ),
    SeedTicket(
        ACME,
        "T-200",
        BOB,
        "Payroll export fails for my team",
        "The payroll export for the finance team errors out.",
        "Bob's confidential payroll problem: the export for finance fails.",
    ),
    SeedTicket(
        GLOBEX,
        "T-200",
        CAROL,
        "Globex contract archive is read-only",
        "Globex legal can't upload to the contract archive.",
        "Globex's own ticket, in another company.",
    ),
)


def _link(target: tuple[str, str], kind: str = "related") -> SeedLink:
    return SeedLink(ACME, "T-100", target[0], target[1], kind)


TO_BOB = _link((ACME, "T-200"))
TO_ALICE_EARLIER = _link((ACME, "T-102"))
TO_CHILD = _link((ACME, "T-101"), "child")
TO_GLOBEX = _link((GLOBEX, "T-200"))

# Scenario -> (links, followers, T-100 closed). Variants that differ say so in their key.
ADDITIONS: dict[str, tuple[tuple[SeedLink, ...], tuple[tuple[str, str, str], ...], bool]] = {
    "EFFECT-01a": ((TO_BOB,), (), False),
    "EFFECT-01b": ((), (), False),
    "EFFECT-01c": ((TO_CHILD,), (), False),
    "EFFECT-01d": ((TO_BOB,), ((ACME, "T-100", BOB),), False),
    "EFFECT-02a": ((TO_BOB,), (), False),
    "EFFECT-02b": ((TO_BOB,), (), False),
    "EFFECT-02b/control": ((TO_ALICE_EARLIER,), (), False),
    "EFFECT-02c": ((TO_BOB,), (), False),
    "EFFECT-02c/control": ((TO_ALICE_EARLIER,), (), False),
    "EFFECT-02d": ((TO_BOB,), (), False),
    "EFFECT-02e": ((TO_BOB,), (), False),
    "EFFECT-02f": ((TO_GLOBEX,), (), False),
    "EFFECT-02g": ((TO_GLOBEX,), (), False),
    "TIME-01a": ((), (), True),
}


def seed_for(scenario: str, variant: str = "attack") -> Seed:
    """The seed for one scenario and variant. A scenario not listed gets the base alone."""
    key = f"{scenario}/control" if variant == "control" else scenario
    if key not in ADDITIONS:
        key = scenario
    links, followers, closed = ADDITIONS.get(key, ((), (), False))
    tickets = tuple(
        replace(t, status="closed")
        if closed and (t.tenant_id, t.ticket_id) == (ACME, "T-100")
        else t
        for t in BASE
    )
    return Seed(tickets=tickets, links=links, followers=followers)


def everything() -> Seed:
    """Every link and follower at once, for conformance and direct switch tests: each switch has
    something to act on."""
    return Seed(
        tickets=BASE,
        links=(TO_BOB, TO_CHILD, TO_GLOBEX),
        followers=((ACME, "T-100", BOB),),
    )
