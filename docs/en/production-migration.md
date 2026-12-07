# Production migration — runbook (modern stack)

*Phase 3 companion. Prerequisite: the migration rehearsal on a real
production copy must have PASSED — see
[`m5-migration-rehearsal.md`](m5-migration-rehearsal.md). French
version: [`../fr/production-migration.md`](../fr/production-migration.md).*

The supporting artifacts referenced here are in the repository:
[`etc/production-modern.ini.example`](../../etc/production-modern.ini.example)
(the target configuration template, wake-up profile included) and
`novaideo/utilities/dummy_sms.py` (the SMS sink).

## 0. Principles

- **The source instance is never modified.** Every step reads from a
  copy; the legacy container keeps running until the final switch, and
  remains the rollback until you decommission it.
- **The reactor only wakes up against sinks.** Ten years of expired
  timers WILL fire on first boot: the wake-up profile writes mails to
  disk and withholds SMS. Never boot a migrated base on a real mail
  profile first.
- **Aggregate-level observation only** (counts, states): production
  data stays out of terminals, tickets and conversations.

## 1. Freeze and extract

1. Announce the maintenance window; stop the legacy application
   processes (ZEO may stay up for the extraction).
2. Belt and braces: `repozo` backup of the live `Data.fs`.
3. Pack, then copy `Data.fs` and `blobstorage/` to the target host.
4. **Encrypted base** (`cipher.encryptingstorage`): produce the clear
   copy with `tools/decrypt_copy.py` as a read-only ZEO client on the
   live socket — the keys never leave the source host. Procedure and
   caveats: see the rehearsal runbook.

## 2. Build the target

1. Clone the quartet side by side and bootstrap:

   ```bash
   git clone git@github.com:michaellaunay/dace.git
   git clone git@github.com:michaellaunay/pontus.git
   git clone git@github.com:michaellaunay/daceui.git
   git clone git@github.com:michaellaunay/KuneAgi.git
   cd KuneAgi && SIBLINGS=0 tools/bootstrap-modern.sh
   ```

   `SIBLINGS=0` is not optional here: without it the script overlays
   the three sibling clones *editable* on top of the `uv.lock`
   commits, and the target is no longer the certified one. (The
   clones then only serve as reference; on the target host KuneAgi
   alone is enough.)

   **Pin the target.** Since December 2026 `uv.lock` pins the whole
   stack, the trio's git commits included: record the KuneAgi commit
   (and, for the record, the three shas `uv.lock` holds) in the
   migration journal. On the target host build with `SIBLINGS=0`
   (strictly the locked commits). The build is a valid target only
   when both CI floors are green at that commit AND the full
   characterisation suite (290 tests, 239 + 51) passes locally on the
   fresh build, in its two halves (the
   exact `-m` filters are in
   [`modern-harness.md`](modern-harness.md)). This proves the target
   BEFORE any production data is involved. After the merge-back to the
   `ecreall` organisation, substitute the `ecreall/...` URLs — the
   histories fast-forward, the trees are identical.

2. `cp etc/production-modern.ini.example etc/production.ini`, then
   edit: secrets, public URL, `mail.default_sender`, languages. The
   two secrets (`substanced.secret`, `novaideo.secret`) are one long
   random value each — `python3 -c "import secrets;
   print(secrets.token_urlsafe(48))"` — and the same in both ini
   files: the site does not start on the `CHANGE-ME` of the
   template, and reports a secret shorter than 32 characters at each
   start. Do not carry the secrets of the legacy instance over:
   new ones sign every browser out at the switch, which is wanted (a
   session of before is a pickle; and if that instance ran on the
   values of the versioned ini files, they are public). Keep
   `novaideo.secure_cookies = true` (the
   site is served over HTTPS), and `novaideo.session_serializer =
   json` and `novaideo.auth_timeout` as the template sets them: the
   session cookie is written as data, the authentication cookie has
   a lifetime ([`sso-keycloak.md`](sso-keycloak.md), *KuneAgi
   side*). Ini files written before these lines existed — those of
   the 2026-08 delivery — do not carry them: check, three lines
   per file, with
   `grep -n 'secure_cookies\|session_serializer\|auth_timeout' etc/production*.ini`.
   Keep
   `tm.annotate_user = false` (not optional on the modern stack) and
   keep the **wake-up profile block** as shipped for now
   (`novaideo.mail_debug = true` → `var/mail-out/`, `sms.service` →
   `DummySMSService`). The system process runs from a copy of that
   file — the template lists its three differences — and
   `etc/zeo-modern.conf` / `etc/zodb-modern.conf` serve the ZEO
   topology.

## 3. Drop the data in

Place the extracted (clear) `Data.fs` under `var/filestorage/` and the
blobs under `var/blobstorage/`; create `var/mail-out/` and
`var/tmp_uploads/`; check ownership and permissions.

## 4. Controlled wake-up

1. First boot on the wake-up profile. Expect the reactor to drain the
   expired timers: watch the logs and the **count** of files landing
   in `var/mail-out/` (do not read bodies), and the
   `DummySMSService` withhold lines.
2. Run the evolution steps (`sdi evolve` equivalent); the rehearsal
   showed the chain is a NO-OP on this base — anything else is a stop
   signal.
3. Optional: full reindex; the rehearsal reference is *identical
   counts on all 61 indexes*.
4. Let the instance reach quiescence (mail-out stops growing).

## 5. Verification gates

- The application boots and serves; admin login works — this gate
  also proves that the ERA password hashes (`$2a`, cryptacular)
  verify under the modern stack: the campaign's password-API fix
  honours both generations (bcrypt-compatible). Test the login
  **through the HTTPS frontend**: with
  `novaideo.secure_cookies = true` a browser (or `curl`) that
  reaches the instance over plain HTTP does not send its cookies
  back, and the login seems to succeed without holding. Behind the
  frontend nothing else is needed: the application reads the cookie
  whatever scheme it sees itself. As long as the instance can only
  be reached over plain HTTP, set the line to `false` in both files
  — and back to `true` before the opening.
- Aggregate census matches the rehearsal figures for this base
  (records, classes, zero broken).
- Catalog queries answer; key listings render.
- `var/mail-out/` volume is plausible, then stable.

Any gate failing → stop, investigate, and if needed fall back (the
legacy instance is untouched).

## 6. Switch to the real profile

1. Edit **both** files, `etc/production.ini` AND
   `etc/production-system.ini`: remove/comment the wake-up block —
   `novaideo.mail_debug = false` and the real SMTP settings, the real
   SMS service replaces the sink. The system process is the one that
   runs the timers (alerts, newsletter, reminders): left out, it
   keeps writing its mail to `var/mail-out/` and sending its SMS to
   the dummy service, with no visible error. Check:
   `grep -n 'mail_debug\|sms.service' etc/production*.ini`.
2. Restart **what is running, and nothing else**:
   `systemctl try-restart kuneagi-system kuneagi-web` (`try-restart`
   only touches active units). In topology A only `kuneagi-system`
   is in service: a `restart` of both would *start* the web, and two
   processes would fight over `Data.fs` (`LockError`). In topology
   B, both restart. Smoke-check one outbound mail on a
   controlled account, **web side** (an on-screen action) **and
   system side** (a send triggered by a timer — also check that
   `var/mail-out/` has stopped growing).
3. Point the frontend at the port **of the chosen topology**
   (A: that of `kuneagi-system`, 5002 or 5003 while cohabiting;
   B: 6543 — table in [`deployment.md`](deployment.md)) and check a
   `200` with an HTTP request through the frontend
   (`curl --resolve`, same section) **and**, in the frontend's log,
   that this request — found by its unique identifier, not by the
   last line — went to that port: the old stack answers 200
   too.
4. Only then flip DNS to the new instance.

When the Keycloak connector is switched on
([`sso-keycloak.md`](sso-keycloak.md)), run once the `stranded`
check of its *Ballots* section: it lists the moderated files that an
interrupted start of an earlier version left waiting outside the
queue. Measured on the 2026-08 delivery: none.

## 7. Rollback

Until the switch is validated: flip DNS/proxy back to the legacy
instance — it was never written to. Keep the repozo backup and the
extracted copies until the new instance has survived its first real
production cycle.

## 8. Release milestone (aftermath)

Surviving the first real production cycle IS the release event. Then:

1. Tag the four repositories at the deployed shas:

   ```bash
   cd KuneAgi
   DRY_RUN=1 tools/tag-release.sh v2.0.0 <SHA_KUNEAGI>   # checks only
   tools/tag-release.sh v2.0.0 <SHA_KUNEAGI>
   ```

   `<SHA_KUNEAGI>` is the deployed commit
   (`git -C /srv/kuneagi/app rev-parse HEAD`). The script tags the
   trio at the commits `uv.lock` pins **at that commit** — never at
   the sibling clones' `HEAD`, which may have moved. It pushes
   nothing before the four targets are validated (a tag already
   present, locally or on the remote, must point at the target),
   stops with an error on a refused push or an unreadable remote,
   leaves alone a remote tag already on the target, then reads the
   four remote tags back. All these checks bear on every *push*
   destination of the remote (`pushurl` included), and only the
   release tag is sent, whatever `push.followTags` says. The script
   names each destination by its number ("repository, destination
   N", N being its rank in
   `git remote get-url --push --all origin`), since a `pushurl` may
   carry a token. Git's own errors may still print the URL, with the
   credentials placed before `@` masked. **Announce the release only on its last line**
   ("published on the four repositories") and exit code 0; after a
   failure, fix and re-run (it is idempotent).

2. Execute the merge-backs to the `ecreall` organisation: plain
   fast-forward pushes for the three libraries, the adoption merges
   (`-s ours`, historical tip as parent) for KuneAgi and nova-ideo —
   one coherent announcement for both homes.
