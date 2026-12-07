# Keycloak connector: members read, Cooperators contribute

*Version française : [`../fr/sso-keycloak.md`](../fr/sso-keycloak.md).*

KuneAgi delegates authentication to a Keycloak server through
standard OpenID Connect. It is the companion of an AlirPunkto
deployment: AlirPunkto creates the cooperative's members in the LDAP
directory, Keycloak federates that directory, and KuneAgi welcomes
the members without a second account or a second password — **all of
them to read, the Cooperators in good standing to contribute**.

## Two levels: reading, contributing

AlirPunkto files every member into *dynamic groups* of the directory,
recomputed at each event and every day:

- `communityMembersGroup` holds **every active member**, ordinary or
  Cooperator;
- `cooperatorsGroup` holds, on top of it, exactly the **Cooperators
  in good standing**: shares owned, yearly contribution valid, no
  sanction. A Cooperator whose contribution lapses leaves it and
  comes back as soon as it is settled.

The connector reads these memberships in the Keycloak claims and
draws two distinct levels from them:

    oidc_sso.required_claim = groups
    oidc_sso.required_values = communityMembersGroup
    oidc_sso.participant_values = cooperatorsGroup

- `required_values` is **the door**: who may sign in, hence read what
  the site reserves to its members;
- `participant_values` is **the right to contribute**: creating an
  idea, commenting, supporting, voting, joining a working group…
  An account signed in without that right is a **reader**.

| Member's situation | On KuneAgi |
|---|---|
| Outside the community (candidate not admitted, foreign account) | refused at the door, no account created |
| Ordinary member | signed in, **read-only**; a notice says so, with `denied_url` |
| Cooperator in good standing | signed in, contributes |
| Ordinary member who became a Cooperator | same account, the right to write comes at the next login |
| Cooperator who loses the status | same account, a reader again; the contributions stay, under the same name |
| Member who leaves the community | refused at the door; every session and the API token are closed at the next request |

### What a reader can do

Consult (every view), search, write to the site's contact, manage
the session, and what an anonymous visitor may do about the
newsletter. **Nothing else.**

The refusal is not a hidden button: it sits where **every action**
is validated (`novaideo/participation.py`), so it holds for a page,
a form post, an AJAX call, a GraphQL mutation or an API token.
Refusing is the default: an action is open to readers only when it
is listed in `READER_ACTIONS` or is a consultation view (`See…`); an
action added tomorrow is therefore closed to them until someone
decides otherwise.

The roles do not move. Every admitted account carries `Member`, which
the application reads to show the content reserved to members; local
roles (`Owner` of an idea, `Participant` of a working group…) stay,
and are found intact the day the right comes back.

### One rule for every account

As soon as `participant_values` is set, **the right to contribute
requires a fresh Keycloak proof**, whatever the path:

- a **local account never bound to the SSO** (historical account,
  local registration if it is open, invitation) is a reader too,
  until its holder links it to their identity as a Cooperator (see
  *A member who already had an account*);
- an **open session** or an **API token** follows the status of the
  account, not that of the day it was opened;
- **site administrators** (`SiteAdmin`) are exempt.

`oidc_sso.local_participation = true` gives the right back to
unbound local accounts. It is a transition switch (leaving historical
members the time to go through the SSO once): while it is on, a
local account contributes without any proof, and a warning says so
at startup.

Without `participant_values` there is one level only: whoever signs
in contributes. Without `required_values` the door is open to the
whole realm. Both cases are reported at startup.

## Keycloak side

In the realm that holds the members, create a client:

- **Client ID**: `kuneagi` (or your choice — mirror it in the ini)
- **Client authentication**: on (confidential client); note the secret
- **Flow**: *Standard flow* only (authorization code)
- **PKCE**: *Proof Key for Code Exchange Code Challenge Method* =
  `S256` (the connector always sends it)
- **Valid redirect URI**: `https://<your-kuneagi>/oidcsso/callback`
- **Scopes**: the defaults suffice; `email` and `profile` must stay

Two settings carry the two levels:

1. **A group membership mapper on the client** (*Client scopes →
   kuneagi-dedicated → Add mapper → Group Membership*): *Token Claim
   Name* = `groups`, *Add to userinfo* on (ID token or access token
   work too: the connector reads all three). *Full group path* may
   stay on: a top-level group then comes as `/cooperatorsGroup` and
   is recognised as `cooperatorsGroup`. The whole value is compared:
   a group lower in the tree (`/guests/cooperatorsGroup`) is another
   group, to be written in full in the ini if it is the one meant.
   The token must carry **both** groups (`communityMembersGroup` and
   `cooperatorsGroup`): do not filter the mapper. The groups
   themselves come from the directory through the group mapper of
   the LDAP federation, the one the other applications already use.
2. **The e-mail address, and whether Keycloak holds it as
   verified**: in the LDAP federation, *Trust Email* makes Keycloak
   announce every address of the directory as verified. KuneAgi no
   longer depends on it to give a historical member their account
   back (they link it themself, see *A member who already had an
   account*); it reads `email_verified` only to **propose** a
   member's change of address, which the member then confirms here
   (*The address of an account*). Know what the switch asserts
   before turning it on: AlirPunkto confirms a new address by a
   message sent to the address **of before**, so the directory can
   hold an address its member never proved to control — which is why
   an account is not handed over on its address here
   (`adopt_by_email`, off), and why a new address is not taken on
   Keycloak's word either.

With AlirPunkto members federated from LDAP, Keycloak's
`preferred_username` is the member's **pseudonym** (the LDAP `cn`
written by AlirPunkto): KuneAgi takes it over, and the member keeps
the same public name in both applications — unless somebody here
already answers to that name (a pseudonym or an address one signs in
with): the account is then created without pseudonym, under the
member's first and last name. `oidc_sso.pseudonym_claim` names
another claim, or `none`. An e-mail address is required — accounts
without one are refused.

Freshness: Keycloak reflects the directory lazily. AlirPunkto asks it
for a synchronisation at every write that changes a group (its
`keycloak_sync` module); the AlirPunkto client needs the `view-realm`
and `manage-users` roles for that. Without them, a change of status
only reaches KuneAgi at the member's next Keycloak authentication.

## KuneAgi side

Add to the `[app:main]` section of **both** deployment inis
(`production.ini` and `production-system.ini`):

    oidc_sso.issuer = https://keycloak.example.org/realms/myrealm
    oidc_sso.client_id = kuneagi
    oidc_sso.client_secret = <client secret>
    oidc_sso.required_claim = groups
    oidc_sso.required_values = communityMembersGroup
    oidc_sso.participant_values = cooperatorsGroup
    oidc_sso.denied_url = https://<your-alirpunkto>/
    oidc_sso.button_title = Cosmopolitical

A line holds one setting and nothing after its value: an ini file
has no comment at the end of a line (`required_values =
communityMembersGroup # members` would make `#` and `members` two
more groups). **The site refuses to start** on an `oidc_sso.*` key
it does not know, on a value it cannot read, on one or two of the
three required keys, or on a level set while the connector is not:
the message names the setting. A typo no longer leaves a gate open.

| Key | Default | Role |
|---|---|---|
| `issuer`, `client_id`, `client_secret` | — | all three required; without them the plugin is inert. The issuer is an `https` address (plain `http` only for a provider on the machine itself) |
| `required_claim` | `groups` | claim read; a dotted path (`realm_access.roles`) walks into the roles |
| `required_values` | (empty: open door) | who may sign in and read; comma or space separated values, one is enough; the whole value is compared (see *Keycloak side*) |
| `participant_values` | (empty: all contribute) | who may contribute; same syntax, same claim |
| `local_participation` | `false` | gives the right to contribute back to unbound local accounts (transition) |
| `denied_url` | — | address appended to the refusal message and to the reader's notice (where to become a member, a Cooperator, where to settle) |
| `recheck_after` | `86400` | how long a proof is good for, in seconds; `0` = no limit |
| `adopt_by_email` | `false` | hands a pre-existing account over to the identity that presents its address (see *A member who already had an account*); off, its holder links it |
| `require_verified_email` | `true` | requires `email_verified` before a change of address is proposed to its holder (*The address of an account*), and to adopt an account where `adopt_by_email` is on |
| `pseudonym_claim` | `preferred_username` | claim that gives a new account its public name; `none`: no pseudonym |
| `local_login` | `false` | leaves the password form to SSO-bound accounts |
| `provision` | `true` | creates the account on first visit |
| `button_title` | `Keycloak` | label of the login-page button |
| `scope` | `openid profile email` | requested scopes |
| `verify_tls`, `timeout` | `true`, `10` | server-to-server calls; never turn `verify_tls` off in production |

Unconfigured, the plugin is inert: no route, no button, nothing
changes. Configured, the login page gains a "Log in with …" button
and two anonymous routes wake up: `/oidcsso/login` and
`/oidcsso/callback`.

Settings of the site itself, in the same section, carry all of the
above:

- `novaideo.secure_cookies = true` keeps the session and
  authentication cookies off plain HTTP — to set wherever the site
  is served over HTTPS. In every case neither cookie can be read by
  a script of the page.
- `novaideo.secret` and `substanced.secret` sign those cookies:
  whoever knows them signs in as anybody. The site does not start on
  the `CHANGE-ME` of the example file, and reports at each start a
  secret shorter than 32 characters. Generate each with
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
- `novaideo.session_serializer = json` writes the session cookie as
  data. Without the line it is a pickle (Pyramid 1.x), and reading a
  pickle runs it: whoever learned `novaideo.secret` would not only
  forge a session, they would run code on the server. The site says
  so at each start while the line is absent.
- `novaideo.auth_timeout = 86400` gives the authentication cookie a
  lifetime: that many seconds without use (sixty at least). Used, it
  is renewed after a tenth of that time. Without the line the cookie
  has none: a copy of it opens the account for as long as
  `substanced.secret` lives.

The modern template (`etc/production-modern.ini.example`) carries
the last two; the site refuses to start on a value it cannot read.
Setting the first empties the sessions under way (a cookie written
the other way is not read): a form already open is to be reloaded,
and the accounts bound to the SSO go through it again — unnoticed
while their Keycloak session lasts. Setting the second closes the
authentication cookies older than that time. To sign **everybody**
out at once — when the site opens, or after a secret was exposed —
change `substanced.secret` (who a browser is) and `novaideo.secret`
(its session, and the references of its forms).

## AlirPunkto side

AlirPunkto's application catalogue already carries the entry of the
deliberative platform, hidden while its URL is empty. Give it
KuneAgi's **SSO entry URL**, and open it to **both audiences** — the
shipped setting, `cooperator`, would hide the link from ordinary
members, who are entitled to read:

    applications.deliberative.url = https://<your-kuneagi>/oidcsso/login
    applications.deliberative.audience = all

A member logged in to AlirPunkto then lands on KuneAgi already
authenticated, without typing anything. KuneAgi, and KuneAgi alone,
then decides what the account may do.

One thing is asked of AlirPunkto itself: that it confirm a member's
new address by a message sent **to that address**, not to the one of
before. Until it does, KuneAgi has the member confirm the address
again here (*The address of an account*), which protects the KuneAgi
account and not the identity upstream (*Current limits*).

## What a login does

1. **Round trip**: anti-CSRF `state`, anti-replay `nonce` and PKCE
   verifier, single use, valid ten minutes. Each tab has its own
   (three at once at most); a link somebody else built undoes none.
2. **Validation**: ID token claims (`iss`, `aud`, `exp`, `nonce`),
   subject cross-checked with the UserInfo endpoint. The provider's
   addresses come from its discovery document, which must be the
   issuer's own and name `https` endpoints.
3. **Status first**: as soon as the groups are known, a right
   Keycloak no longer vouches for (reading, contributing) is
   withdrawn from the account already bound — before any other
   check, so that a login stopped further down (missing address,
   disabled account) does not leave the former right in place.
   **Door** next: without the required membership, refusal, and the
   session of that browser is closed.
4. **Identity**: the account is found by the **OpenID Connect
   subject** (`sub`), remembered on the Person. A change of address
   in AlirPunkto is not applied on Keycloak's word: the account
   keeps its address, the new one waits, and it becomes the address
   of the account when the member confirms it here (*The address of
   an account*). A subject met for the first time whose address
   is the one of a **pre-existing account** is not given that
   account: the login is refused, the member is told to link it
   (next section), and no second account is created. The match is on
   the accounts' **e-mail field**, case ignored: a pseudonym shaped
   like the address does not count. If two accounts carry the
   address, or if the account is already bound to another identity,
   the login is refused too. An account already bound is recognised
   even when the answer carries no address; a first visit without
   address is refused. Otherwise the account is created exactly as
   `ConfirmRegistration` would: under `principals['users']`,
   pseudonym-first naming, `Member` and self-`Owner` roles, `active`
   state, random local password — in a language the site speaks (the
   `locale` claim, else the browser's, else the site's).
5. **Status**: the right to contribute, as observed, is recorded on
   the account with the date of the proof. From that instant it
   holds for every session of the account, both ways.
6. **Login**: like the form, returning to the page asked for — never
   off the site. The browser session is marked as opened by the SSO
   for that account (see *One door for bound accounts*).

Members deactivated by an administrator stay so: SSO honours the same
gate as the form (`active` state or `SiteAdmin`).

## A member who already had an account

A historical member has a KuneAgi account, with a password. Their
first SSO sign-in is refused, with a message that says what to do:

1. sign in **once with the password** of the account (the login form
   can send a new one by e-mail);
2. choose **"Link my account"** in the notice shown after that
   sign-in, within ten minutes;
3. authenticate at Keycloak, which asks for it again even if a
   session is open there.

Back on KuneAgi the account is theirs under the SSO: same
contributions, same roles, and the status Keycloak gives the
identity. What the link changes on the account:

- its **password is replaced** by a random one and its **API token
  is revoked** (a site administrator keeps the password, as does
  every account where `local_login = true`: see *One door for bound
  accounts*); the links to choose a password that it was sent and
  did not use are removed;
- its address stays the one it had: the provider's, when it differs,
  is proposed to its holder (*The address of an account*);
- from then on it signs in through the SSO only.

What is checked: the member holds the account (its password, given
in this browser session less than ten minutes before) and holds the
identity (an authentication at Keycloak later than the request,
`auth_time`, as for an API token). The link is refused — and nothing
is changed — if the identity already has an account here (two
accounts are not merged), if the browser is no longer signed in to
the account that asked, or if Keycloak merely remembered a session.
A link that cannot be honoured never falls back to an ordinary
sign-in, which would create a second account.

**Why not on the address.** Handing an account to whoever presents
its address trusts the provider on that address — and, through it,
every application that can write it there.
`oidc_sso.adopt_by_email = true` restores that behaviour: the
address must be verified and carried by exactly one account, and
that account must hold no more than a member's rights
(administrators, moderators, examiners always link); the account
adopted loses its password and its token as above. Turn it on only
where every address at the provider is verified by a message sent
**to that address**, which AlirPunkto does not do today for a change
of address. A warning says so at each start.

**If the identities are renumbered** at the provider (a realm
rebuilt, a directory federated anew), the subjects change and the
bound accounts are no longer recognised: the member is refused,
their address being already bound to another identity. A site
administrator detaches the account, from `pshell`:

    >>> request.root = root
    >>> from novaideo import oidc_sso
    >>> person = oidc_sso.find_person_by_email('member@example.org')
    >>> oidc_sso.unbind_subject(root, person)
    >>> import transaction; transaction.commit()

The account is a local one again, without password or token: its
holder asks for a password by e-mail, signs in and links it.

Detaching takes the account from the identity it had — and from
whoever held that identity. So it also **closes every browser
session of the account**: the authentication cookie of a browser
that signed in up to the detachment names nobody any more, on any
page, for good, and whether or not the connector is still
configured. (The cookie carries the moment its browser signed in,
which a renewal of the cookie does not change; one written before
cookies carried it is closed with the others.) A session opened
afterwards is marked for the binding it was opened under: bound to
another identity, the account does not take a session of its former
binding for one of the new. The links to choose a password that were
sent and not used are removed, and so is an address that waited for
its confirmation. Before detaching, check that the address of the
account is its holder's: that is where the new password link goes.

## The address of an account

The address of an account receives its messages and, where the
account has a password door (a site administrator, `local_login`,
an account detached later), the links that recover it. Keycloak
vouching for an address does not make it one its member reads:
AlirPunkto confirms a change by a message to the address **of
before**. So a change is **proposed** by the provider and
**applied** by the member:

1. Keycloak gives another address than the account's, vouches for it
   (`email_verified`, unless `require_verified_email = false`) and no
   other account here carries it. The account **keeps its address**;
   the new one waits, and a message is sent to it. The message names
   neither the account nor its holder — whoever reads that mailbox
   may be somebody else.
2. The member, **signed in here**, opens the link of the message.
   The page (`@@confirmaddress`) shows the two addresses and asks.
3. They confirm, by the form of that page: the new address is the
   account's, and the links to choose a password that were sent to
   the mailbox of before are removed.

Reading the mailbox is not enough (the link opened signed out leads
to the login page; opened by another account, it does nothing),
being signed in is not enough either, and following a link changes
nothing by itself: the change is a form post of that session.

- A link works **once**, for **two days**. The page sends another
  message on request: ten minutes apart, **five messages at most**
  for one address, each replacing the link of the one before. The
  first message leaves by itself, the next ones only when asked: a
  mailbox that is not the member's is not written to for ever.
- At each sign-in a notice reminds the member that an address waits,
  with the link to that page.
- Nothing waits any more as soon as Keycloak gives the address of
  the account again, an address it does not vouch for, or one
  another account carries. If another account took the address
  meanwhile, the confirmation is refused.
- The **profile form** of a bound account has no address field: its
  address changes at the cooperative, then is confirmed here. (A
  local account still changes its address in its profile, as it
  always did.)
- The address of a **new** account is the one Keycloak gives at its
  first visit: see *Current limits*.

## One door for bound accounts

An account bound to the SSO no longer goes through a password,
neither on the web form nor on the API's JSON login
(`@@json_login`): otherwise a password reset by e-mail would walk
around Keycloak. The form refuses it and points at the button, and
no reset message is sent for it. Site administrators (`SiteAdmin`)
keep the form — no lock-out if Keycloak is down.
`oidc_sso.local_login = true` reopens the password to all.

The rule is kept on the session itself, whatever opened it: a
browser session of a bound account that was not opened by the SSO
(or by the account's API token) — the login form of the management
interface, a social-network connector, a password from before the
binding — is sent through the SSO at its first page load, and
refused on anything else. Likewise the social-network connectors no
longer create an account when `required_values` keeps the door, and
do not open a bound one.

The mark a session carries names the binding it was opened under:
an account detached and then bound again — to the same identity or
to another — does not take a session of its former binding for one
the SSO opened (*A member who already had an account*).

A session left idle longer than the site's session lifetime (seven
hours) goes through the SSO again in the same way, unnoticed while
the Keycloak session lasts.

## How long a proof lasts

The status is observed at login. So that it does not outlive a change
indefinitely, a proof is only good for `recheck_after` seconds:

| Age of the last proof | Page load | Form, AJAX, API |
|---|---|---|
| up to `recheck_after` | served according to the status | served according to the status |
| beyond | sent through Keycloak, unnoticed while the Keycloak session lasts | served **as a reader's**: nothing is written |
| beyond twice | same | refused; an API token stops working until the next SSO login |

A change of status that **is observed** does not wait for that delay:
it applies at once to every session. In particular, a departure from
the community observed by Keycloak closes every session and every
token at its next request, even with `recheck_after = 0`. The delay only bounds the case
where the member never goes through Keycloak again. Administrators
and local accounts are not concerned by the redirect. The delay
applies as soon as one of the two levels is restricted — with a door
and no second level too: a member who left does not keep writing by
form posts.

The default delay, one day, matches AlirPunkto's daily scan;
shortening it narrows the window at the cost of more round trips.

## API token of a bound account

The holder of a bound account does not know its local password
(random at creation). Its "API token" page therefore offers to
**confirm the identity through the SSO** — to every bound account,
including an administrator or when `local_login` is on (the password
field is then offered as well):

- Keycloak asks for the authentication again (`prompt=login`,
  `max_age=0`);
- KuneAgi requires it (`auth_time`) to be **later than the departure
  of the request**, thirty seconds of clock skew aside: a session
  Keycloak merely remembered is not enough;
- the token can be generated up to **five minutes after the
  authentication itself** — one deadline, the time spent at Keycloak
  counts;
- the confirmation is good **once**. It is recorded on the account
  in the database and spent in the transaction that writes the
  token: two simultaneous requests conflict, the second one is
  retried and finds it spent;
- only the browser that confirmed spends it: an old form posted
  from another device is refused without cancelling the confirmation
  under way.

Local accounts keep typing their password.

A token is the account: the page shows it to **its holder only**. A
site administrator who opens the page of a member reads that a token
exists, not the token. Linking or adopting an account revokes the
token it had.

GraphQL checks the `X-Api-Key` header whenever it is presented,
public site or not: it names the account the call runs for, and an
unknown, revoked, expired **or empty** key gets a 401 instead of
being served as an anonymous call or under the identity of a cookie
lying around.

For a web client from another origin, the `OPTIONS` preflight is
answered before any key check, private site included, and allows the
`X-Api-Key` header. `graphql.cors_origins` (in `[app:main]`) lists
the admitted origins, space separated; `*` by default, the
historical behaviour. The key is an explicit header a browser never
sends on its own: allowing it does not lend a visitor's cookie
session to another site.

## Ballots

Electors drawn at random (moderation of ideas, proposals, reports,
registrations) are drawn among the accounts that **hold the right to
contribute**. A Cooperator whose proof expired stays eligible for the
draw; a reader is not.

**Being drawn is not voting.** Casting a vote also takes a proof
that is not too old (`oidc_sso.recheck_after`). An ordinary session
is sent back to Keycloak by itself when its proof expires; a site
administrator's is not, so that they are never locked out. An
administrator who is a Cooperator and whose proof expired therefore
no longer sees the vote action: they sign in again with the SSO
button to get it back.

The rule holds for **every ballot**, not only the drawn ones: the
college of a working group (admission, exclusion, publication,
amendments, corrections) keeps only its members who are Cooperators,
and the vote itself is refused to whoever is not or no longer one,
site administrators included. A request to join a group none of
whose members can vote is accepted, as for an empty group; one whose
ballot cannot start is not kept, and the member applies again. An
author who
publishes their proposal keeps that right without being a Cooperator
(a site administrator, say), but their two first votes — duration of
the cycle, publication — are written in the ballot boxes only if
they may vote. The same goes for the marks given to the members of
a working group. A proposal submitted to moderation before this
version, and decided after, is published without those two votes:
the author's right on the day of the submission was not written
down.

**A ballot paper names the candidates of its ballot.** When the
form that judges the amendments of a proposal is refused (a line
left empty), it is shown again from what the browser sent — and it
described whatever object the browser had named there: the text of
an amendment of another working group, for one. The candidates are
now those of the ballot kept on the server. A paper that names
anything else, names a candidate twice, or carries a judgment the
ballot does not offer is refused and shows nothing of it; the vote
and the count ignore what is not a candidate of theirs.

**No elector, no decision.** At go-live that pool may be empty or
nearly so: while few Cooperators have bound their account, the draw
finds nobody (the author of a content is never their own elector).
A site administrator keeps every power of administration without
being a Cooperator, but enters the pool only as one, like anyone.
The anonymous author of a content is left out of the draw like a
named one, their anonymity on screen untouched.
Once the connector is configured, KuneAgi no longer decides by
default in that case: the file **stays waiting**, in the state where
it would wait for its ballot.

| File | Without the connector (historical) | With the connector |
|---|---|---|
| idea submitted to moderation | published outright | stays "submitted" |
| proposal submitted to moderation | published outright | stays "submitted" |
| moderated registration | accepted outright | stays pending |
| reported content | report dismissed without a vote | stays reported |

The ballot starts by itself **when the next Cooperator** who can
vote **signs in through the SSO**: the waiting files are then taken
up one by one, and their authors get the usual message announcing
the ballot. A new report on a content already waiting retries the
draw too. Each hold is written to the application log
(`moderation: no elector available…`).

**A ballot starts in one transaction or not at all.** What the
engine writes along the way is held back until the ballot is
complete, so there is never a ballot half built to find, to finish
or to clean: if the start fails — even with electors at hand — or
if the server stops in the middle, nothing of it remains and the
file simply still waits (`moderation: the ballot … could not
start`). A file is written in the queue only when it has to wait,
in the transaction that leaves it waiting; it leaves the queue in
the transaction that starts its ballot, or when it no longer waits
(decided by a moderator, removed). Nothing ever removes a ballot: a
vote already cast is not lost to a retry.

The push notification that tells an elector of their ballot leaves
**once the transaction is committed**, like the e-mails: when two
sign-ins take the same file up at once, the request that is run
again tells nobody twice, and only the elector of the ballot that
was kept is told.

**What an earlier version left.** A database that ran a version in
which a start could be interrupted — any version before this
connector, and its first states — can hold a ballot process
**without a ballot box**: nobody can vote in it. It is no longer
taken for the ballot of its file. The file keeps waiting, and the
shell is removed in the transaction that starts its ballot; an
application to a working group stuck behind such a shell can be made
again, and no longer counts against its own limit. Only what holds
no vote, no voter and no process to vote in is removed; a read error
is an error, never a reason to remove.

A file such a shell had taken **out of the queue** is put back by an
administrator, once, after the update (`pshell`):

    >>> request.root = root
    >>> from novaideo import moderation_hold
    >>> [(kind, list(content.state))
    ...  for kind, content in moderation_hold.stranded(root)]
    >>> moderation_hold.requeue_stranded(root)
    >>> import transaction; transaction.commit()

`stranded` lists the files in their waiting state, of a kind that is
moderated, with no ballot in which somebody can vote, and in no
queue; `requeue_stranded` queues them and returns their number —
their ballot starts when the next Cooperator who can vote signs in.
Both answer nothing while the connector is not configured (a file
without elector is decided by default there). No step of the
database evolution does it: the migration runbook reads anything but
an empty evolution as a stop signal.

Two requests that deal with the same file at once — two sign-ins
that take it up, a sign-in and a moderator who decides it, a
submission replayed after a conflict — write the same objects: the
storage refuses the second one, which is run again and sees what the
first did. A submission is not duplicated, a file does not get two
ballot boxes.

Meanwhile the existing remedies stay open: a moderator can archive
a submitted idea, a site administrator can remove a registration.
There is no screen to publish or accept a waiting file by authority
(see *Current limits*).

**Keep `oidc_sso.local_participation = false`.** Setting it to
`true` to fill the pool would also give unbound local accounts the
right to publish and vote, without their Cooperator status having
been checked.

## Security notes

The ID token arrives straight from the token endpoint over verified
TLS with client authentication — the one flow where OpenID Connect
Core (§3.1.3.7.6) lets the TLS channel stand in for a local signature
check; its signature is not verified locally. `verify_tls = false`
voids that justification (a warning says so at startup). For the
same reason the discovery document must be the issuer's own (the
`issuer` it announces is the one configured) and its three endpoints
`https` addresses: otherwise the sign-in is refused and the document
is not kept. Keep the client secret out of the repository.

**Forms.** The form library trusted the hidden field that names the
object a form edits (`__objectoid__`): whoever could post a form —
the registration form is open to anybody — could have its values
written on any object of the site, another member's address and
password included. KuneAgi seals that reference
(`novaideo/form_guard.py`): it is signed for the member, for the
form (its view, and the object that view is about) and for the
field, and a form that comes back with any other reference is
refused ("This form is no longer valid"), before anything is read or
written. The real fix belongs in the `pontus` fork, where the edited
object should be chosen by the server.

**Actions.** The right to contribute is checked where actions are
validated and, a second time, where they are run: a view that does
not validate no longer runs an action for a reader.

**Cookies.** See *KuneAgi side*. Unless
`novaideo.session_serializer = json` is set, the session cookie is a
pickle (Pyramid 1.x): it is then exactly as safe as
`novaideo.secret` is secret — whoever learns it runs code on the
server (audit of December 2026, §4, S1). The authentication cookie
lives as long as `novaideo.auth_timeout` says, without end by
default.

## Current limits

- Logout stays local: leaving KuneAgi does not close the Keycloak
  session.
- Two levels only: Keycloak roles are not translated into KuneAgi
  roles (moderator, examiner…), which a site administrator still
  grants. A moderator must be a Cooperator to act.
- A reader does not edit their KuneAgi profile nor keep favourites:
  strictly reading. A reader still writes a few marks that concern
  their own account only: alerts and comments read, the progress of
  the guided tour, the push subscription of their browser.
- The proof is the account's, not the session's: a browser session
  goes back through Keycloak when the proof of its account expires,
  or after seven idle hours — not at intervals of its own.
- AlirPunkto's bootstrap files its administrator account in both
  groups: on KuneAgi that account is a Cooperator like any other,
  and gets no KuneAgi role.
- Detaching an account whose identity was renumbered (see *A member
  who already had an account*) has no screen: it is done from
  `pshell`, one account at a time.
- Automatic processing (deadlines, closing of ballots) goes on for
  the contents of a member who became a reader; the member no longer
  votes in them. An elector already appointed who becomes a reader,
  or a working-group member who became a reader, is still counted in
  the ballots under way: the early closing waits for them, the
  deadline takes over.
- A file waiting for electors (see *Ballots*) has no screen for an
  administrative decision: it waits for a Cooperator to sign in. If
  the site lastingly counts a single Cooperator, their own moderated
  contents will not leave the wait.
- Pseudonym and name are taken at account creation and not
  resynchronised afterwards; a new address is proposed to its holder
  and applied once confirmed (*The address of an account*).
- The address of a **new** account is the one Keycloak gives at its
  first visit, and nothing is sent to it to confirm. AlirPunkto
  proves an address when a member registers, not when they change
  it: a member who changed theirs there before ever coming here
  arrives with an address nobody proved. And whatever KuneAgi does
  with an address, whoever reads the mailbox the directory holds can
  ask AlirPunkto for a new password there, and come in through the
  SSO. The fix belongs in AlirPunkto: confirm a change by a message
  to the **new** address.
- An empty ballot box that an interrupted start left on a content
  without tying it to its process (the other kind of leftover) is
  not removed: it reads as a ballot nobody voted in. For an
  application to a working group it bars a new one until its
  validity period is over.
- A local account (never bound) still changes its address in its
  profile without a confirmation, as it always did.
- A change of status that no login comes to observe is only applied
  when the proof expires (`recheck_after`), and depends on Keycloak's
  freshness.
