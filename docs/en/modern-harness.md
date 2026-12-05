# The modern harness (Python 3.12)

*Phase 3 companion. French version: [`../fr/modern-harness.md`](../fr/modern-harness.md).*

Three layers, all versioned:

1. **The test harnesses** (`novaideo/testing.py` and each library's
   `testing.py`) are dual-stack: they first take the historical path,
   and only fall back (mailer override, fresh storage) on the modern
   configuration conflict. The same working tree serves both stacks.
2. **One lock for every pin**: `pyproject.toml` (PEP 621) declares
   the dependencies and `uv.lock` pins them all — PyPI releases *and*
   the git commits of the trio and satellites. A given KuneAgi commit
   always rebuilds the same environment; the `py312-tests` workflow
   builds it exactly as a deployment does (`SIBLINGS=0`).
3. **The integrated development environment** — this document.
   `tools/bootstrap-modern.sh` runs `uv sync --locked` into
   `.venv312`, then, for cross-repo work, overlays the sibling
   checkouts *editable* over the locked commits:

```bash
git clone git@github.com:michaellaunay/dace.git
git clone git@github.com:michaellaunay/pontus.git
git clone git@github.com:michaellaunay/daceui.git
git clone git@github.com:michaellaunay/KuneAgi.git
cd KuneAgi
tools/bootstrap-modern.sh
.venv312/bin/python -m zope.testrunner --test-path=. -s novaideo
```

Siblings present → editable overlays; absent (or `SIBLINGS=0`) → the
commits locked in `uv.lock`. The script ends by running
`tools/patch_graphql1_py312.py` (the GraphQL schema is graphene-1-era;
the tool ports the installed era stack — idempotent). `uv` is taken
from `PATH`; without it the script installs a private copy in `.uv/`.

The legacy twin is unchanged: `./run.sh test -s novaideo` runs the
certified 2017 container (it still reads `setup.py`, kept as a
legacy-only shim). Both must stay green.

## Dependency discipline (pyproject + uv, 2026-12-05)

- **`uv.lock` is the only source of pins.** It replaces
  `constraints-modern.txt` and `tox.ini`; nothing is installed
  outside it (`uv sync --locked` fails if the lock lags
  `pyproject.toml`).
- **Moving pins is a deliberate act**: `uv lock --upgrade` (everything
  allowed), or `uv lock --upgrade-package ecreall-dace` to advance one
  git head. Re-run the suite, commit `uv.lock`.
- **Held back on purpose** (see the comments in `pyproject.toml`):
  `pyramid<2` (substanced), the graphene-1 quartet
  (`graphene==1.4.2 graphql-core==1.1 graphql-relay==0.4.5
  promise<2.1`, ported in place — promise included), and
  `setuptools<81` (pulled by deform 3; pyramid 1.10 needs
  `pkg_resources` at run time).
- **Git sources are direct references** in `pyproject.toml`
  (`ecreall_dace @ git+https://…`): PyPI's 2017 `ecreall_*` releases
  and the withdrawn `graphql-wsgi` can never be picked by accident.
- `[tool.uv] link-mode = "copy"`: the graphene port rewrites installed
  files, which must not be links into uv's shared cache.
- The packages to port are located through `sysconfig` **without
  importing them** (importing crashes before the port: the bootstrap
  paradox).
- On the legacy side, `setup.py` keeps the 2017 metadata (including
  `graphql-wsgi`, which is how the buildout finds the era egg in its
  cache) and defers to `pyproject.toml` on Python ≥ 3.7.

## Writing behaviour-level tests (campaign idioms)

The 2026-07 characterisation campaign settled these idioms — use them
when pinning new process families:

- **Drive actions by node id** through `getAllBusinessAction`, and
  FILTER by `process_id` when the node name is common (`creat` exists
  on several families at the root).
- **Content-creating actions** take
  `{'_object_data': <content instance>}`; required extra keys surface
  as `KeyError` — pin them (`explanation`, `roles`, the nested
  `change_password` mapping, `password`).
- **Pin action sets exactly** (set equality of
  `process_id + '.' + node_id`) per role and per state — the gates ARE
  the security model. Remember the dace-level SiteAdmin override: the
  admin sees every action, so negative pins need a plain member or the
  anonymous user.
- **Authors must be real Persons**: alert flows read `user_locale`,
  which the raw substanced admin lacks.
- **Substanced's audit subscriber** (LoggedIn) reads
  `request.context` — set it (the root) on the test request.
- **Importing a behaviours module** from a test primes the historical
  import cycle: `import novaideo.views` first.
- **Coverage**: measure with `--source=novaideo` (module form) on the
  single test module — pointing coverage at a process sub-package
  breaks collection; run the full suite bare, in its own invocation.

### Conducting a ballot in a test

The decision node of a moderation ballot completes at the BALLOT
DEADLINE in production (the vote sub-process is timer-closed). After
the last vote, invoke the node's completion directly — the very code
path the deadline runs:

    action = subject.ballot_processes[0].get_actions('start_ballot')[0]
    action.after_execution(subject, request)

Read the REAL electors from the ballot report (the draw is random and
every member is in the urn — including freshly created ones).

### Running the suite (two halves)

The full run has outgrown one invocation; certify in two passes whose
counts must sum:

    zope.testrunner ... -m '!novaideo.tests.test_(question_lifecycle|user_lifecycle|invitation_lifecycle|registration_lifecycle|reports_lifecycle|ballot_conduct|moderate_registration)'
    zope.testrunner ... -m 'novaideo.tests.test_(question_lifecycle|user_lifecycle|invitation_lifecycle|registration_lifecycle|reports_lifecycle|ballot_conduct|moderate_registration)'
