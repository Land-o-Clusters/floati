"""The operator identity shipped source must not name — derived, never spelled.

Two suites assert that no operator account name reaches shipped product source.
Both used to spell the account name as a string literal, and that made them the
one class of fence the publication pipeline cannot carry: the public exporter
maps the operator's account name to the project's public handle, so the
PUBLISHED copies of those tests asserted the *handle* was absent — a different
string, one the exporter itself writes into other public files, and one that
would still be absent if the account name leaked. The fence passed either way,
because after projection it was no longer looking for the thing it guards.

⇒ A FENCE THAT IS ITSELF REDACTED BY THE PIPELINE IT GUARDS IS REWRITTEN INTO A
FENCE FOR SOMETHING ELSE.

So the forbidden values are read at run time from two places and never spelled,
and every module that uses this helper projects byte-identically:

* `floati.identity_fence.owner_words` — the owner's account from the one private
  file, which the export leaves behind. The public checkout has no such file, so
  there this part has nothing to look for. The export itself searches everything
  it publishes for these words, plain and encoded, before it can publish.
* `Path.home()` — the account running the suite, so a contributor who hardcodes
  *their own* home path is caught too. Its full path is used and never its bare
  basename: a bare account name is a substring test, and names like `runner` or
  `root` occur inside ordinary identifiers here, so that form would report the
  English language rather than a defect.
"""

from __future__ import annotations

from pathlib import Path

from floati.identity_fence import HOME_PREFIX, owner_words


def assert_source_names_no_operator(case, relative_path: str) -> None:
    """Fail `case` if the shipped source at `relative_path` names an operator."""

    source = Path(relative_path).read_text(encoding="utf-8")
    case.assertNotIn(HOME_PREFIX, source)
    case.assertNotIn(str(Path.home()), source)
    account = owner_words().get("account")
    if account is not None:
        case.assertNotIn(account.casefold(), source.casefold())
