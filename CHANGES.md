# Changelog

## Unreleased
### Keycloak connector for the Cooperators - 2026-12-05
- ``novaideo.oidc_sso`` gains two levels, read from one claim
  (``oidc_sso.required_claim``): ``oidc_sso.required_values`` says
  who may sign in and read - with AlirPunkto,
  ``communityMembersGroup`` - and ``oidc_sso.participant_values`` who
  may contribute - ``cooperatorsGroup``, the Cooperators in good
  standing. Both are evaluated at every login and recorded on the
  account, so a change of status applies at once to all its
  sessions; a proof is good for ``oidc_sso.recheck_after`` seconds
  (one day by default).
- New ``novaideo.participation``: a signed-in account without the
  right to contribute is a reader. The refusal is enforced where
  every action is validated (web, AJAX, GraphQL, API token), refusing
  by default; readers keep consultation, search, contact, their
  session and the newsletter. Roles are left untouched.
- Behaviour change once ``participant_values`` is set: a local
  account never bound to the SSO is a reader too, until its holder
  signs in through Keycloak as a Cooperator.
  ``oidc_sso.local_participation = true`` lifts that for a
  transition. Site administrators are exempt.
- The identity of record is the OpenID Connect subject, stored on the
  Person: a change of address is followed instead of creating a
  duplicate, and a pre-existing account is only adopted on a verified
  address (audit S6), on a unique, case-insensitive match of the
  e-mail field. Accounts bound to the SSO no longer use a password,
  on the form or on ``@@json_login``, site administrators excepted.
- PKCE (S256), ten-minute round trip, and a post-login redirect that
  never leaves the site, on the SSO and on the login form (audit S7).
- A departure from the community observed by Keycloak is recorded on
  the account and closes every session and API token at the next
  request, whatever ``recheck_after``. A status Keycloak no longer
  vouches for is withdrawn before any other login check.
- Electors drawn at random are drawn among the accounts that hold
  the right to contribute.
- A bound account gets its API token after a forced re-authentication
  at the provider (``/oidcsso/login?reauth=1``): ``auth_time`` later
  than the request, one five-minute deadline counted from it, spent
  once in the transaction that writes the token. GraphQL now checks
  ``X-Api-Key`` whenever it is presented, on a public site too; an
  invalid key gets a 401 (it used to be served as an anonymous
  call). The ``OPTIONS`` preflight is answered before any key check
  and allows ``X-Api-Key``; new ``graphql.cors_origins`` setting
  (``*`` by default, as before). An empty key is a key (401), and
  a form that does not carry the SSO confirmation no longer cancels
  it.
- No elector, no decision: with the connector configured, a
  moderated idea, proposal, registration or report whose draw finds
  nobody is held instead of being decided by default
  (``novaideo/moderation_hold.py``); its ballot starts when the next
  Cooperator signs in. Unchanged without the connector.
- Electors are Cooperators only: a site administrator keeps every
  power but is drawn only with the status; the member behind an
  anonymous author is no longer drawn for their own content.
- The same rule in every ballot: the college of a working group
  keeps its Cooperator members only, and the vote is refused to
  whoever is not one, site administrators included.
- A ballot that fails to start is undone and reported
  (``BallotNotStarted``) instead of being left half started; a held
  file then stays held. A content is marked ``reported`` once.
- A moderated file enters the waiting queue before its ballot starts
  and leaves it once started, so a failure at the first start no
  longer strands it. A discarded ballot takes back only the roles it
  granted and leaves no ballot box behind.
- Publishing one's own proposal writes the author's two first votes
  only if the author may vote. Casting a vote takes a proof that is
  not older than ``recheck_after``, site administrators included.
  The same for the marks given to working-group members.
- A held file leaves the queue only if somebody can vote in its
  ballot; what an interrupted start left behind is removed and the
  ballot started again. A failure while a process graph is built
  leaves no orphan process.
- Creating a proposal, an amendment or a correction no longer dies
  on ``HTMLParser.unescape`` (gone since Python 3.9) inside
  ``html_diff_wrapper``.
- A ballot starts in one transaction or not at all: the commits the
  engine makes while it builds one wait for the end of the request
  (``engine_commits_deferred``), a start that fails is taken back by
  a savepoint, timers included, and a write conflict replays the
  request - on GraphQL too. Nothing removes a ballot any more; the
  undoing by hand of the previous entries is gone. An application to
  a working group whose ballot never started can be made again.
- Behaviour change: a pre-existing local account is no longer handed
  over to the identity that presents its address
  (``oidc_sso.adopt_by_email``, ``false`` by default). Its holder
  links it: one sign-in with its password, then "Link my account"
  within ten minutes and a fresh authentication at the provider.
  Attaching an account replaces its password and revokes its API
  token; an account with more than a member's rights is never
  adopted. A change of address is followed only when verified.
- One door for bound accounts, kept on the session: a session the
  SSO (or the account's API token) did not open is sent to the SSO
  or refused. No password reset for a bound account; the
  social-network connectors create no account where
  ``required_values`` keeps the door.
- Behaviour change: the site does not start on an ``oidc_sso.*``
  setting it does not know or cannot read (a typo, a comment after a
  value, an issuer that is not ``https``), nor on a discovery
  document that is not the issuer's. Groups are compared whole.
  New ``oidc_sso.pseudonym_claim``.
- New ``novaideo.form_guard``: the reference to the object a form
  edits (``__objectoid__``) is sealed for the member, the form and
  the field. The form library wrote the posted values on whatever
  object the browser named - the registration form included.
- The right to contribute is checked again where an action is run.
  ``@@correctallitems`` and the JSON creation of an idea validate
  before they act; voting on a correction takes ``may_vote``.
- Closed: the contact form no longer writes to addresses it did not
  offer; ``webservices_finder`` is the administrators' (audit S5);
  a listing is served to whoever may open its page; a banner click
  counts on a published announcement only; an API token is shown to
  its holder only.
- Cookies are ``HttpOnly``, and ``Secure`` with the new
  ``novaideo.secure_cookies = true`` (audit S12). Behaviour change:
  the site does not start on the placeholder secret of the example
  file, and reports at each start a signing secret shorter than 32
  characters.
- Behaviour change: the address of a bound account no longer
  follows the provider's by itself. A new address is proposed: a
  message is sent to it, and it becomes the account's when its
  holder, signed in, confirms it (``@@confirmaddress``; a link is
  good once, for two days; five messages at most per address). The
  profile form of a bound account has no address field. The unused
  password-reset links of an account are removed when it is bound,
  when its address changes and when it is detached.
- Detaching an account (``oidc_sso.unbind_subject``) closes all its
  sessions: an authentication cookie now carries the moment its
  browser signed in, and those signed in until then are refused on
  every page, connector configured or not. A session is marked for
  the binding it was opened under.
- The vote form on amendments describes the candidates of its
  ballot only (it described any object a returned form named). A
  ballot paper holds judgments of the ballot on candidates of the
  ballot; an unknown judgment no longer stops the count.
- Push notifications (OneSignal) leave once the transaction is
  committed.
- A ballot process nobody can vote in, left by a start interrupted
  under an earlier version, is no longer taken for the ballot of
  its file: it is removed when that ballot starts, and no longer
  bars an application to a working group - which no longer counts
  against its own ceiling. ``moderation_hold.requeue_stranded``
  puts back in the queue the files such a shell took out of it
  (once, from ``pshell``).
- New ``novaideo.session_serializer`` (``pickle`` by default,
  ``json`` in the modern template): the session cookie written as
  data; the site reports at each start that pickle is in use. New
  ``novaideo.auth_timeout`` (seconds; absent by default, one day in
  the template): a lifetime for the authentication cookie. Both are
  read strictly; setting the first ends the sessions under way.
- French strings for the SSO button and the new messages.
  ``docs/{en,fr}/sso-keycloak.md`` rewritten (Keycloak, KuneAgi and
  AlirPunkto sides). Suite 290/290 (239+51).
### pyproject, uv.lock and library upgrade - 2026-12-05
- Packaging moves to a PEP 621 ``pyproject.toml``; ``uv.lock`` is the
  only source of pins and now locks the git commits of the trio and
  satellites too. ``constraints-modern.txt``, ``tox.ini`` and the
  empty ``requirements.txt`` are removed; ``setup.py`` remains as a
  legacy-only shim for the Python 3.6 golden master.
  ``tools/bootstrap-modern.sh`` runs ``uv sync --locked``
  (``SIBLINGS=0`` for a deployment) and the ``py312-tests`` workflow
  builds through it.
- 48 dependencies upgraded, 10 dropped (gunicorn, profilehooks,
  ZODB3, the at-rest encryption layer - now the optional
  ``encryption`` extra): known advisories go from 72 to 3. Held on
  purpose: pyramid 1.10.8 (substanced), the graphene-1 stack,
  setuptools < 81.
- Fixed: URL previews raised ``AttributeError`` with every modern
  ``metadata_parser`` (guarded by ``UrlMetadataTests``); four
  ``NotImplemented`` guards in the comment process failed on
  Python 3.14. Suite 139/139 (89+50); also green on 3.13 and 3.14.
- Counter-audit fixes (external review of the branch): Dublin Core
  metadata (mappings in ``metadata_parser`` 2) broke the preview and
  with it the comment or idea being saved; the legacy
  ``get_metadata`` was handed a default where it takes a strategy;
  thumbnails raised ``AttributeError`` on Pillow >= 10
  (``Image.ANTIALIAS`` -> ``Image.LANCZOS``). Suite 141/141 (91+50).
  Guides: the real-profile switch covers ``production-system.ini``
  too, the target is built with ``SIBLINGS=0``, ``DACE_SOCKET_URL``
  goes on both the web and system units while cohabiting, and the
  shortener needs its public URL set.
- Second counter-audit pass: the Dublin Core guard test now uses
  ``dc:description`` (read by both parser generations; the dotted
  spelling keeps a modern-only test) - suite 142/142 (92+50). Guides:
  ``systemctl try-restart`` so topology A never starts the web,
  ``DACE_SOCKET_URL`` applies at unit restart only, final shortener
  import after freezing creations, release tags on the ``uv.lock``
  shas.
- Third counter-audit pass: ``tools/tag-release.sh`` tags the four
  repositories at the deployed commits (trio from ``uv.lock``),
  validates every target before the first push, fails on a refused
  push and reads the remote tags back. Guides: frontend target per
  topology (A serves on the system port, not 6543) with an HTTP check
  through the frontend before DNS; a code upgrade restarts the ZEO
  server before its clients.
- Fourth counter-audit pass: ``tools/tag-release.sh`` rejects a
  local tag that is not a commit, treats an unreadable remote as an
  error (dry run included) and skips a repository whose remote tag
  already points at the target. Guides: the pre-DNS check also reads
  the upstream nginx actually contacted, since the old stack answers
  200 on the same page.
- Fifth counter-audit pass: ``tools/tag-release.sh`` checks, pushes
  to and verifies every push destination of the remote (a ``pushurl``
  made it verify the wrong repository) and sends the release tag only
  (``--no-follow-tags``). Guides: the pre-DNS probe carries a unique
  identifier and its own log line is read, not the last one.
- Sixth counter-audit pass: ``tools/tag-release.sh`` names each push
  destination by repository and rank instead of its URL, which may
  embed a token; git's own errors may still print the URL, with the
  credentials placed before ``@`` masked.
- ``etc/zeo-modern.conf`` and ``etc/zodb-modern.conf`` enter the
  repository; the ini template spells out the system-process
  differences; compiled ``.mo`` catalogues are now packaged.
- ``docs/{en,fr}/audit-2026-12.md``: full audit, including the open
  application-security findings.
### Clean server deployment - 2026-08-21
- ``deploy/systemd/`` ships three hardened units (zeo, web, system)
  and ``docs/{en,fr}/deployment.md`` describes the clean layout that
  replaces the historical /home/admin-as-root installation: a
  dedicated no-shell service account, /srv/kuneagi with code, data
  and configuration separated, two topologies (single system
  process on file://, or ZEO + web + system as the era ran), the
  wake-up-to-live switchover, upgrades and repozo backups.
### Production wake-up fixes - 2026-08-21
- The migration night proved the wake-up profile for real and fixed
  what only a real boot could reveal: the mailer sink is installed by
  ``main()`` through direct utility replacement (``novaideo.mail_debug``,
  the ``testing.py`` pattern - including ``pyramid_mailer.debug``
  conflicts with the one substanced pulls); the template mirrors the
  legacy includes (``deform_treepy``, ``pyramid_retry``,
  ``dace.wosystem`` for web workers - bare ``deform`` has no includeme
  on deform 3, pontus installs it) and documents the two-process
  topology (the system ini derives as ``start_system.bash`` does);
  logging sections make the reactor re-arming visible at INFO.
  Suite recertified 137/137 (87+50) with the fixes.
### Keycloak single sign-on (OpenID Connect) — 2026-08-15
- Members federated by Keycloak — created by AlirPunkto in the
  cooperative deployments — sign in through the standard
  authorization-code flow: ``novaideo/oidc_sso.py``, two anonymous
  routes (``/oidcsso/login``, ``/oidcsso/callback``), a guarded
  button on the login page, first-login provisioning that mirrors
  ``ConfirmRegistration`` (pseudonym-first naming, Member+Owner,
  active), inert unless the ``oidc_sso.*`` settings are present.
  Nine characterisation tests pin the contract (suite 128 -> 137);
  setup guide ``docs/en/sso-keycloak.md``.
### Rename — 2026-07-17
- The historical typos leave the code (nothing persisted): the
  ``pseudo_react`` callers move to daceui's ``action_informations``
  (the typo alias remains on the daceui side — apply the daceui rename
  first); the ``${nember}`` i18n variable becomes ``${number}`` in
  ``see_notations`` AND across the catalogues (pot, fr, de — the
  compiled fr ``.mo`` patched in place, same-length replacement, new
  msgid verified resolving); ``get_random_users(nember)`` becomes
  ``number`` (all callers positional).

### Fix — 2026-07-17: latent bug #4 (moderated-registration fallback)
- The no-electors fallback of ``moderate_registration`` could never
  complete: it forced ``['accepted']`` and sent the confirmation, then
  died on the shared ``alert_user(...)`` line whose ballot-bound
  ``alert_data`` only the ballot branch defines (``UnboundLocalError``
  in the imported historical source — a torn write). The under-review
  notification now lives in the ballot branch alone; the fallback
  accepts outright and the whole entry path completes. The pinning
  test was flipped in conscience and guards the repair.

### Unit-test campaign, deepening — 2026-07-17
- The suite grows from 116 to 128 tests: the `contentreportdecision`
  ballot is CONDUCTED to its verdict (6 tests — elector draw excluding
  only the author, per-elector `referendumprocess.vote` on the
  content, majority-against → censor / majority-for → ignore, either
  verdict revoking `LocalModerator` and blocking re-reporting;
  referendum behaviours 100 %, reports behaviours 91 %), and the
  `moderate_registration` variant is pinned (6 tests — the candidacy
  judged before the door opens, refusal and elector silence both
  removing it; user_management behaviours 61 %). The decision nodes
  complete at the BALLOT DEADLINE in production; the tests invoke the
  node's `after_execution` after the last vote — the very code path
  the deadline runs.
- The full suite is now certified in TWO HALVES (78 + 50): the single
  run has outgrown one invocation — see the modern-harness document.

### Unit-test campaign, process-family batches — 2026-07-17
- The suite grows from 78 to 116 tests, all green on BOTH stacks: the
  QUESTION lifecycle (9 tests — behaviours 81 %, the closing cascade
  of a validated answer pinned), the PERSON lifecycle (9 tests — the
  user_management security core at 50 %, role replacement and the
  nested password-change contract pinned), the INVITATION lifecycle
  (7 tests — 76 %, the gates inverting across the mail link), the
  REGISTRATION arc (7 tests — the anonymous entry path, its 4-day
  expiry, and the modernisation regression below), and the
  REPORT/MODERATION cycle (6 tests — 85 %, censor replacing the whole
  state, moderator-gated restore, the closed reason referential).
- Test-harness idioms are consolidated in
  `docs/en/modern-harness.md` (behaviour-level testing section).

### Fix — 2026-07-17
- **Modernisation regression** (caught by the Registration-arc tests):
  substanced's password API drifted across the stacks — the era class
  exposed ``pwd_manager``, the modern one a ``hash_new_password``
  staticmethod — which crashed the ``Preregistration`` constructor on
  Python 3.12. ``person.py`` now honours whichever is present; the
  encode → store → verify chain is proven end to end by the new tests.

### Unit-test campaign, first batches — 2026-07-16
- The suite grows from 29 to 78 tests, all green on BOTH stacks:
  T1 pins the 2006 French dates parser (16 tests — including the
  sharpened header bug: both boundary days escape the « sauf le … »
  filter); T1b pins the pure vein of `utilities/util` (18 tests) and
  the two pure `pseudo_react` helpers; T2a pins the `pseudo_react`
  metadata composers functionally (13 tests — dispatch registries,
  payload families, exact role-dependent action sets).
- Coverage: french_dates_parser 16 % → 57 %, ical_date_utility
  18 % → 41 %, utilities/util 22 % → 32 %, pseudo_react 16 % → 26 %.

### CI repair — 2026-07-16
- golden-master (red since M4): `graphql-wsgi` returns to the requires
  **conditionally** (`sys.version_info < (3,7)`) so the legacy
  buildout finds its era egg again; the modern stack keeps installing
  it from source.
- py312-tests (never green before): every pip line now runs under
  `constraints-modern.txt` (upstream drift caged — substanced
  1.0.post1 pulling pyramid 2.1); the era graphene stack is installed
  explicitly (promise stays on the era pin 2.0.2 and
  `tools/patch_graphql1_py312.py` ports it too); `graphql-wsgi` is
  requested by bare name (the constraint carries the pinned URL); the
  porting tool is located via `sysconfig` without importing the
  not-yet-ported packages; `lxml` becomes a declared requirement.


### Phase 3 / M4 — 2026-07-16 (Python 3.12)

- **The golden-master suite is green on Python 3.12: the same 29
  tests, 0 failures, 0 errors** — on dace/pontus/daceui 2.0.0.dev0,
  substanced 1.0b1, deform 3, Chameleon 4 (`constraints-modern.txt`).
  The legacy container keeps running the same working tree: the test
  harness is dual-stack (it first takes the historical path, and only
  falls back — mailer override, fresh storage — on the modern
  configuration conflict).
- Application changes are two one-line shims (``deform.compat`` in
  ``data_manager``, ``hypatia._compat`` in ``dateindex``); everything
  else is dependency archaeology: ``graphql-wsgi`` was withdrawn from
  PyPI (installed from its source, faassen/graphql-wsgi);
  ``html_diff_wrapper`` needs the maintained fork (py3.11 regex-flags
  fix); the GraphQL schema is graphene-1-era and the era stack
  (graphene 1.4.2, graphql-core 1.1, graphql-relay 0.4.5, promise 2.3
  override) is ported in place by ``tools/patch_graphql1_py312.py``.
- Version bumped to 2.0.0.dev0; a ``py312-tests`` workflow runs the
  suite on the modern stack alongside the golden-master workflow.


### Fork maintenance — 2026-07-13 (`michaellaunay/KuneAgi`)

- Repository forked from `ecreall/KuneAgi`; maintenance resumed by Michaël Launay (Logikascium), with KuneAgi as the reference trunk of the Nova-Ideo modernisation. Intellectual property: KuneAgi-specific developments are copyright Cosmopolitical.coop (rights transferred by Laurent Zibell); the underlying Nova-Ideo base is copyright Logikascium (Ecréall's IP, acquired in 2024). License unchanged (AGPL v3+).
- `README.rst` and `CHANGES.rst` converted to Markdown (`README.md`, `CHANGES.md`); README retitled from "Nova Ideo" to "KuneAgi" and rewritten with the repository status, converted operating instructions (annotated where outdated: Google "less secure apps" removed, historical Docker Hub release images unmaintained) and the modernisation roadmap.
- Build metadata updated: fork URLs, maintainer field, Markdown `long_description`, Python 3.6 classifier; minimal `pyproject.toml` added (PEP 518 `[build-system]` only — metadata stays in `setup.py` until the Phase 3 packaging migration); `MANIFEST.in` updated for Markdown files. The Python package name (`novaideo`) and all module paths are unchanged, to keep existing ZODB databases loadable.
- Buildout `sources.cfg`: `ecreall_dace`, `ecreall_pontus` and `ecreall_daceui` repointed to their maintained forks (`michaellaunay/{dace,pontus,daceui}`). Known remaining issue for Phase 1: the `cryptacular` source still references a Mercurial Bitbucket URL (service discontinued in 2020).
- Added a GitHub Actions **smoke** workflow (`python:3.6-buster` container: `compileall` over the `novaideo` package plus a packaging metadata check). The full legacy build (buildout + ZEO + test suite) is the Phase 1 "golden master" deliverable and will get its own workflow then.
- `.gitignore` extended to exclude delivery artifacts (patches, diffs, archives) and `git apply` leftovers.
- Bilingual documentation structure added (`docs/en/`, `docs/fr/`), including the worklog / fil de l'eau and the documentation policy (`docs/README.md`).

### Planned (modernisation roadmap → 2.0.0)

- Phase 1: reproducible legacy build + green CI (golden master).
- Phase 2: exhaustive documentation (architecture, auto-generated BPMN catalogue of the business processes, docstrings, glossary).
- Phase 3: Python 3.12, Pyramid 2.x, ZODB 6, maintained substanced fork; removal of dead dependencies (velruse → OIDC, yampy2 removed, xlrd → openpyxl, graphene 3); pytest; PEP 621 packaging with `uv`; ruff; gradual typing.
- Phase 4: frontend rebuilt on SolidJS + TypeScript + Vite over the GraphQL API (strangler-fig strategy).
- Phase 5: ZODB data-migration tooling, modern Docker images and CI/CD. Module dotted names (including the `novaideo` package) frozen to preserve ZODB pickles.
- Reunification with the nova-ideo lineage into a single trunk (KuneAgi specifics as configuration profiles), in coordination with Cosmopolitical.coop.

### Inherited unreleased changes (upstream `1.4.dev`, 2017–2023)

- No entries were recorded upstream for this version; the repository nevertheless contains the whole 2017–2019 Nova-Ideo development plus the KuneAgi-specific work up to 2023-03-02 — notably the cooperative-governance features (ballots, citizenship), German translations, mailer/SPF work and Docker updates.

## 1.3 — 2017-02-25

- When anonymous, use the browser language for the language of the user interface.
- Add Challenges feature.
- Add Questions feature.

## 1.2 — 2017-01-06

- Remove runtime pyramid_robot dependency, this avoids a dependency on robotsuite that depends on lxml. Add optional lxml dependency in `buildout:eggs`.

## 1.1 — 2016-09-15

- Improved ergonomics and fix some issues.

## 1.0 — 2016-06-28

- Initial version.
