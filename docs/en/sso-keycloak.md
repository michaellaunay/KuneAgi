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
  until its holder comes in through the SSO button as a Cooperator —
  the account is then adopted (see *Identity*);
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
   stay on: `/cooperatorsGroup` and `cooperatorsGroup` are both
   recognised. The token must carry **both** groups
   (`communityMembersGroup` and `cooperatorsGroup`): do not filter
   the mapper. The groups themselves come from the directory through
   the group mapper of the LDAP federation, the one the other
   applications already use.
2. **The e-mail address held as verified**: in the LDAP federation,
   turn *Trust Email* on (AlirPunkto verified the address at
   registration). It is only required to **adopt a pre-existing
   KuneAgi account** with the same address; new accounts do not
   depend on it. Without it, historical members do not get their
   account back, and therefore stay readers.

With AlirPunkto members federated from LDAP, Keycloak's
`preferred_username` is the member's **pseudonym** (the LDAP `cn`
written by AlirPunkto): KuneAgi takes it over, and the member keeps
the same public name in both applications. An e-mail address is
required — accounts without one are refused.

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

| Key | Default | Role |
|---|---|---|
| `issuer`, `client_id`, `client_secret` | — | all three required; without them the plugin is inert |
| `required_claim` | `groups` | claim read; a dotted path (`realm_access.roles`) walks into the roles |
| `required_values` | (empty: open door) | who may sign in and read; comma or space separated values, one is enough |
| `participant_values` | (empty: all contribute) | who may contribute; same syntax, same claim |
| `local_participation` | `false` | gives the right to contribute back to unbound local accounts (transition) |
| `denied_url` | — | address appended to the refusal message and to the reader's notice (where to become a member, a Cooperator, where to settle) |
| `recheck_after` | `86400` | how long a proof is good for, in seconds; `0` = no limit |
| `require_verified_email` | `true` | requires `email_verified` to adopt a pre-existing account |
| `local_login` | `false` | leaves the password form to SSO-bound accounts |
| `provision` | `true` | creates the account on first visit |
| `button_title` | `Keycloak` | label of the login-page button |
| `scope` | `openid profile email` | requested scopes |
| `verify_tls`, `timeout` | `true`, `10` | server-to-server calls; never turn `verify_tls` off in production |

Unconfigured, the plugin is inert: no route, no button, nothing
changes. Configured, the login page gains a "Log in with …" button
and two anonymous routes wake up: `/oidcsso/login` and
`/oidcsso/callback`.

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

## What a login does

1. **Round trip**: anti-CSRF `state`, anti-replay `nonce` and PKCE
   verifier, single use, valid ten minutes.
2. **Validation**: ID token claims (`iss`, `aud`, `exp`, `nonce`),
   subject cross-checked with the UserInfo endpoint.
3. **Status first**: as soon as the groups are known, a right
   Keycloak no longer vouches for (reading, contributing) is
   withdrawn from the account already bound — before any other
   check, so that a login stopped further down (missing address,
   disabled account) does not leave the former right in place.
   **Door** next: without the required membership, refusal, and the
   session of that browser is closed.
4. **Identity**: the account is found by the **OpenID Connect
   subject** (`sub`), remembered on the Person. A change of address
   in AlirPunkto is therefore followed (the KuneAgi address is
   updated) instead of creating a duplicate. Failing that, a
   pre-existing account with the same address is adopted, once, if
   the address is verified. The match is on the accounts' **e-mail
   field**, case ignored, and must be **unique**: a pseudonym shaped
   like the address does not count, and if two accounts carry the
   address neither is adopted (the login is refused, for the
   administrator to merge). An address already bound to another
   identity is refused. An account already bound is recognised even
   when the answer carries no address; a first visit without address
   is refused. Otherwise the account is created exactly as
   `ConfirmRegistration` would: under `principals['users']`,
   pseudonym-first naming, `Member` and self-`Owner` roles, `active`
   state, random local password.
5. **Status**: the right to contribute, as observed, is recorded on
   the account with the date of the proof. From that instant it
   holds for every session of the account, both ways.
6. **Login**: like the form, returning to the page asked for — never
   off the site.

Members deactivated by an administrator stay so: SSO honours the same
gate as the form (`active` state or `SiteAdmin`).

## One door for bound accounts

An account bound to the SSO no longer goes through a password,
neither on the web form nor on the API's JSON login
(`@@json_login`): otherwise a password reset by e-mail would walk
around Keycloak. The form refuses it and points at the button. Site
administrators (`SiteAdmin`) keep the form — no lock-out if Keycloak
is down. `oidc_sso.local_login = true` reopens the password to all.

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
and local accounts are not concerned by the redirect.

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
amendments) keeps only its members who are Cooperators, and the vote
itself is refused to whoever is not or no longer one, site
administrators included. A request to join a group none of whose
members can vote is accepted, as for an empty group. An author who
publishes their proposal keeps that right without being a Cooperator
(a site administrator, say), but their two first votes — duration of
the cycle, publication — are written in the ballot boxes only if
they may vote. The same goes for the marks given to the members of
a working group. A proposal submitted to moderation before this
version, and decided after, is published without those two votes:
the author's right on the day of the submission was not written
down.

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

A file is written in the queue **before** its ballot starts and
leaves it only once the ballot is started. If the start fails — even
with electors at hand — whatever was created is undone (ballot box,
processes, the role of the electors named for this ballot only) and
the file waits for the next sign-in (`moderation: the ballot … could
not start`).

If the server is stopped while a ballot starts, a ballot in which
nobody can vote may remain (no ballot box, or no vote process). A
file therefore leaves the queue only if its ballot is **usable**;
otherwise that remainder is removed at the next sign-in
(`moderation: removing the unusable … ballot`) and the ballot is
started again.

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
voids that justification (a warning says so at startup). Keep the
client secret out of the repository.

## Current limits

- Logout stays local: leaving KuneAgi does not close the Keycloak
  session.
- Two levels only: Keycloak roles are not translated into KuneAgi
  roles (moderator, examiner…), which a site administrator still
  grants. A moderator must be a Cooperator to act.
- A reader does not edit their KuneAgi profile nor keep favourites:
  strictly reading.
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
  resynchronised afterwards; the address is.
- A change of status that no login comes to observe is only applied
  when the proof expires (`recheck_after`), and depends on Keycloak's
  freshness.
