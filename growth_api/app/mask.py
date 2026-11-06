"""Email_Mask: the one-way rendering of a referred user's email address.

Requirements 17.1, 17.2 and 17.3. A creator may see which users they referred; a creator may
not be handed those users' contact details. So the guarantee here is narrow and exact: no code
path returns more of the local part than its first character. It is not "never returns the
input" -- an address that already is its own mask, "a*****@vyomquant.in", comes back unchanged,
and that is within the bound rather than an exception to it.

Two consequences shape the implementation.

The replacement is a fixed run, not one per hidden character. A proportional run would publish
the local part's length, and for a short local part a length plus a first character narrows a
guess materially. `"alice@vyomquant.in"` and `"a@vyomquant.in"` therefore produce the same
`"a*****@vyomquant.in"` (R17.3): a one-character local part is not a special case here and does
not advertise itself as one.

A degenerate address takes the constant and loses its domain. Returning the input unchanged
when it does not look like an address is the obvious shortcut, and it is exactly how a full
address reaches a creator's page — one malformed-looking row, one unmasked value rendered. The
fail-closed branch costs nothing: the admin area needs the unmasked address (R17.6) and reads
the column directly, so this module never has to be the readable path.

Standard library only, and deliberately no application imports: this is a leaf, callable from
`scope.py` and `portal.py` without a cycle.
"""
from __future__ import annotations

#: The hidden run. Fixed, so its length carries no information about the input, and a constant
#: rather than a literal so the property test for Property 16 can assert the output's length is
#: exactly 1 + len(REPLACEMENT) without restating the run.
REPLACEMENT = "*****"


def mask_email(address: str | None) -> str:
    """Render `address` as its local part's first character, the fixed run, then the domain.

    Returns the bare `REPLACEMENT` for anything that is not a usable address, so the caller
    has no input value to fall back to and nothing to decide.
    """
    if not isinstance(address, str):
        # None is the realistic case — a NULL email column — but bytes, an int or any other
        # object lands here too. A type check rather than `is None` keeps the contract
        # "nothing but a string is ever echoed" true without trusting the caller's typing.
        return REPLACEMENT

    # Split at the LAST "@", which makes the local part as long, and therefore the masked
    # region as large, as the address allows. It is also the correct reading: a quoted local
    # part may itself contain "@", so for '"alice@home"@vyomquant.in' the domain is
    # vyomquant.in. Splitting at the first "@" instead would treat 'home"' as part of the
    # domain and render it, which leaks the tail of a local part the quoting hid.
    local, _, domain = address.rpartition("@")

    # `rpartition` returns the whole string as `domain` when the separator is absent, so an
    # address with no "@" and an address whose local part is empty ("@vyomquant.in") both
    # arrive with an empty `local`. The empty string arrives that way as well. All three are
    # degenerate and all three take the constant, with no domain: for an input this far from
    # an address there is no part that is known to be safe to keep.
    if not local:
        return REPLACEMENT

    # `local[:1]` is one code point, and slicing rather than indexing needs no length check.
    # The domain is passed through untouched, which is what R17.1 asks for and what makes the
    # masked value still recognisable to the creator as, say, a corporate account.
    return local[:1] + REPLACEMENT + "@" + domain
