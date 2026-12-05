# Clean server deployment

This guide replaces the historical installation (everything under
`/home/admin`, processes launched by root, a frozen Docker image)
with a legible deployment: **a dedicated service account, never
root, code separated from data and configuration, systemd in
charge**. The shipped units live in `deploy/systemd/`.

## Principles

- **One service account per application**, with no login shell. The
  name `kuneagi` is recommended (one service, one account — should
  MESHS or another Zope application join the server one day, it gets
  its own); `zope` works identically if you hold to tradition: adapt
  `User=`/`Group=` in the units.
- **root launches nothing**: it installs the units and reads the
  journals. The processes run under the service account.
- **Code ≠ data ≠ configuration**: a code upgrade never touches
  `var/`, and `etc/` (which carries secrets) does not live in git.

## Layout

    /srv/kuneagi/
      app/        git clone of KuneAgi, at the PINNED head
                  (the venv lives in app/.venv312, made by bootstrap)
      var/        THE DATA: filestorage/, blobstorage/, mail-out/,
                  tmp_uploads/, log/ — exclusive property of the service
      etc/        production.ini, production-system.ini,
                  zeo-modern.conf, zodb-modern.conf — out of git, 0640
      backups/    repozo backups

The shipped ini files reference `%(here)s/../var` and the ZODB/ZEO
confs use `$INSTANCE = .`: with `WorkingDirectory=/srv/kuneagi` in
the units, everything resolves unmodified.

## Installation

    # 1. Account and layout (root)
    useradd --system --home-dir /srv/kuneagi --create-home \
            --shell /usr/sbin/nologin kuneagi
    install -d -o kuneagi -g kuneagi -m 750 \
            /srv/kuneagi/{app,var,etc,backups}

    # 2. The code, at the pinned head (as kuneagi)
    sudo -u kuneagi git clone https://github.com/michaellaunay/KuneAgi.git \
            /srv/kuneagi/app
    sudo -u kuneagi git -C /srv/kuneagi/app reset --hard <PINNED_SHA>
    sudo -u kuneagi bash -c 'cd /srv/kuneagi/app && SIBLINGS=0 bash tools/bootstrap-modern.sh'

    #    (bootstrap builds app/.venv312 from pyproject.toml + uv.lock:
    #    the pinned KuneAgi commit fixes every dependency, the trio's
    #    git commits included. It uses uv, and installs a private copy
    #    in app/.uv/ when the host has none. SIBLINGS=0 = strictly the
    #    locked commits.)

    # 3. Data and configuration (from the migration delivery
    #    kuneagi-migre-YYYYMMDD: its var/ and etc/ drop in as-is)
    tar xzf kuneagi-migre-YYYYMMDD.tar.gz
    cp -a kuneagi-migre-YYYYMMDD/var/. /srv/kuneagi/var/
    cp -a kuneagi-migre-YYYYMMDD/etc/. /srv/kuneagi/etc/
    chown -R kuneagi:kuneagi /srv/kuneagi/var /srv/kuneagi/etc
    chmod 640 /srv/kuneagi/etc/*.ini

    # 4. systemd (root)
    cp /srv/kuneagi/app/deploy/systemd/*.service /etc/systemd/system/
    systemctl daemon-reload

## Two topologies

**A. Simple (small instance, one process).** The system process also
serves the web and carries the reactor; `zodbconn.uri` stays on
`file://` (as shipped). One process at a time on a FileStorage.

    systemctl enable --now kuneagi-system

> **Troubleshooting — lock held at startup.** A looping
> `LockError` on `Data.fs.lock` means another process holds the
> base (`fuser -v var/filestorage/Data.fs` names it). A
> FileStorage admits one process only: in topology A, ZEO and the
> web must be stopped (`systemctl mask kuneagi-zeo` forbids any
> resurrection through dependencies; `unmask` on topology-B day).
> Never delete the `.lock`: it dies with its holder.

**B. Faithful to the legacy (ZEO + web + system).** Switch
`zodbconn.uri` to `zconfig://%(here)s/zodb-modern.conf#main` in
**both** ini files, then:

    systemctl enable --now kuneagi-zeo kuneagi-web kuneagi-system

The web (port 6543, several threads) does not carry the reactor; the
system process (port 5002, a single worker) does — the era's
architecture, stripped of the pass-through encryption layer.

## Cohabiting with the old stack (until switchover)

The legacy container runs on the host network: it already holds,
on the loopback, port **5002** (its system process) and the
reactor socket **12345**. As long as it lives — and it must live
until victory, it is the rollback — the modern stack takes ports
of its own:

    # waitress port of the system process: 5003
    sed -i 's/^listen = 127.0.0.1:5002/listen = 127.0.0.1:5003/' \
        etc/production-system.ini
    # reactor socket: 12346 (drop-in, survives unit upgrades)
    # — on BOTH units: the system process listens there, web pushes to it
    for unit in kuneagi-system kuneagi-web; do
        mkdir -p /etc/systemd/system/$unit.service.d
        printf '[Service]\nEnvironment=DACE_SOCKET_URL=tcp://127.0.0.1:12346\n' \
            > /etc/systemd/system/$unit.service.d/cohabitation.conf
    done
    systemctl daemon-reload

(`DACE_SOCKET_URL` requires dace at the "overridable socket"
fix level.) The web workers are *clients* of the reactor: every timer
created by an on-screen action is pushed to it. Without the variable
they aim at 12345 — the old stack's reactor, which would receive the
new stack's timers. Check: `systemctl show -p Environment kuneagi-web
kuneagi-system` must give the same address twice. **That command
shows the configuration, not the process**: after a `daemon-reload`,
a unit already running keeps the old socket until it restarts. Lay
both drop-ins before the first start; otherwise `systemctl
try-restart kuneagi-system kuneagi-web`, and only then check a timer
(`ss -ltnp | grep 12346` shows the reactor listening). After
victory, keep these ports — they are now the house's. The frontend
target depends on the topology: see "First boot and switchover".

### The URL shortener replaced

The nginx block `/urlmetadata/` served the 2016 service living in
the legacy container (port 5123). Its successor
([michaellaunay/urlshortener](https://github.com/michaellaunay/urlshortener),
Pyramid 2, same routes and alphabet — the 2016 codes survive)
deploys standalone on the same pattern as KuneAgi: an
`urlshortener` account, `/srv/urlshortener/{app,var,etc}`, the
`deploy/systemd/urlshortener.service` unit from its repository,
port **5124** while cohabiting (the legacy holds 5123), old
database imported through `python -m
urlshortener.tools.import_legacy`.

Three points before cutting the old service:

- **Public URL.** Set `urlshortener.base_url` (or
  `URLSHORTENER_BASE_URL`) to the full public URL, nginx prefix and
  trailing slash included: `https://<domain>/urlmetadata/`. The
  default points elsewhere: new short links would be minted on an
  address that does not answer.
- **Import report.** Run with `--dry-run` first and read the report:
  the importer *refuses* some 2016 rows (illegal or reserved code,
  disallowed scheme, control characters…) rather than altering them.
  Every refused row is a link that will die: decide case by case.
- **Resolution.** Check on 5124 that a few existing codes (old and
  recent) do redirect, before touching nginx.

- **Last links.** Any code minted on the old service after its
  database was copied will be missing on the new one. Right before
  the switchover: freeze creations on the legacy side, copy the
  database again, **re-run the import** on that final copy (it is
  idempotent: codes already present count as `skipped_existing`),
  then change the upstream.

The switchover is then the nginx upstream `urlmetadataws`:
`127.0.0.1:5123` → `127.0.0.1:5124`, and turning the legacy
container off no longer depends on it.

## First boot and switchover

The shipped inis are in **wake-up profile** (`novaideo.mail_debug =
true`: every outbound message drops into `var/mail-out/`). Watch the
journals (`journalctl -u kuneagi-system -f` — timer re-arming shows
at INFO) and `var/mail-out/`, then run the runbook switchover
(`docs/en/production-migration.md`, §6): `novaideo.mail_debug =
false`, real SMTP, real SMS service — in `production.ini` **and**
`production-system.ini` (the system process is the one sending the
timers' mail) —, `systemctl try-restart kuneagi-system kuneagi-web`
(active units only: in topology A the web must stay stopped), web
and system smoke tests, DNS.

In front: nginx (or varnish) carries TLS; waitress reads the
`X-Forwarded-*` headers. **The proxy target depends on the
topology** — in A, `kuneagi-web` is stopped and nothing listens on
6543 (pointing nginx there = 502):

| Topology | Who serves the site | Frontend target (cohabiting) | Frontend target (legacy off, original ports) |
|---|---|---|---|
| **A** (system process alone) | `kuneagi-system` | `127.0.0.1:5003` | `127.0.0.1:5002` |
| **B** (ZEO + web + system) | `kuneagi-web` | `127.0.0.1:6543` | `127.0.0.1:6543` |

Before touching DNS, prove the whole chain **through the frontend**,
from the server:

    ss -ltnp | grep -E ':(5002|5003|6543)\b'      # who really listens
    curl -sS -o /dev/null -w '%{http_code}\n' \
        --resolve <domain>:443:127.0.0.1 https://<domain>/@@login

Expected: `200`. A `502` = the frontend aims at a port with no
service.

**A `200` is not enough while cohabiting**: the old application
serves `/@@login` too, and a frontend still aimed at the old instance
satisfies this check. Read, for that very request, the upstream
actually contacted. The default nginx access log does not carry it;
add it (`http` context for the format, the site's `server` block for
the log), then `nginx -t && systemctl reload nginx`:

    log_format upstream '$time_local "$request" $status -> $upstream_addr';
    access_log /var/log/nginx/kuneagi-upstream.log upstream;

Replay the probe **with a unique identifier**, and read the line of
*that* request — never the last one in the log: the frontend also
serves `/urlmetadata/` and real traffic, which interleave within the
same second.

    probe="probe-$(date +%s)-$RANDOM"
    curl -sS -o /dev/null -w '%{http_code}\n' \
        --resolve <domain>:443:127.0.0.1 "https://<domain>/@@login?probe=$probe"
    grep -F "probe=$probe" /var/log/nginx/kuneagi-upstream.log

Exactly one line must come out, with status `200` and, at its end,
`-> 127.0.0.1:5003` in topology A (cohabiting) or
`-> 127.0.0.1:6543` in topology B. No line = the probe did not go
through this frontend; any other address (the old stack's port) = the
frontend has not switched. Either way, leave DNS alone.

## Operations

- **Journals**: `journalctl -u kuneagi-web -u kuneagi-system`.
- **Code upgrade**:

      sudo -u kuneagi git -C /srv/kuneagi/app fetch origin
      sudo -u kuneagi git -C /srv/kuneagi/app reset --hard <NEW_SHA>
      sudo -u kuneagi bash -c 'cd /srv/kuneagi/app && SIBLINGS=0 bash tools/bootstrap-modern.sh'
      systemctl try-restart kuneagi-zeo
      systemctl try-restart kuneagi-system kuneagi-web

  The ZEO server **first**, its clients next: `runzeo` runs from the
  same environment, and without a restart it would stay on the old
  code (the December upgrade moves ZEO from 6.2 to 6.3) facing fresh
  clients. In topology A the unit is inactive and the line does
  nothing. Check:
  `systemctl show -p ActiveEnterTimestamp kuneagi-zeo kuneagi-web kuneagi-system`.

  `try-restart`, not `restart`: it only relaunches active units. In
  topology A, `restart` would start the web next to the system
  process — two processes on one FileStorage, `LockError`.

- **Backups** (daily, cron or systemd timer, kuneagi account):

      /srv/kuneagi/app/.venv312/bin/repozo -B -z \
          -r /srv/kuneagi/backups \
          -f /srv/kuneagi/var/filestorage/Data.fs

- **Hardening**: the units set `NoNewPrivileges`, `PrivateTmp`,
  `ProtectSystem=strict`, `ProtectHome` and only allow writes to
  `/srv/kuneagi/var`.

## Docker note

The legacy image (`ecreall/kuneagi:master`, Python 3.6) is retired.
A modern image remains open work (phase 5); this bare-metal + systemd
deployment is today's reference path.
