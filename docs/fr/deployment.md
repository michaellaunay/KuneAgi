# Déploiement propre sur serveur

Ce guide remplace l'installation historique (tout dans `/home/admin`,
processus lancés par root, image Docker figée) par un déploiement
lisible : **un compte de service dédié, jamais root, le code séparé
des données et de la configuration, systemd aux commandes**. Les
unités livrées vivent dans `deploy/systemd/`.

## Principes

- **Un compte de service par application**, sans shell de connexion.
  Le nom `kuneagi` est recommandé (un service, un compte — si un jour
  MESHS ou une autre application Zope rejoint le serveur, elle aura
  le sien) ; `zope` fonctionne à l'identique si la tradition vous est
  chère : adaptez `User=`/`Group=` dans les unités.
- **root ne lance rien** : il installe les unités et regarde les
  journaux. Les processus tournent sous le compte de service.
- **Code ≠ données ≠ configuration** : une mise à jour du code ne
  touche jamais `var/`, et `etc/` (qui porte des secrets) ne vit pas
  dans git.

## Arborescence

    /srv/kuneagi/
      app/        clone git de KuneAgi, à la tête ÉPINGLÉE
                  (le venv vit dans app/.venv312, créé par bootstrap)
      var/        LES DONNÉES : filestorage/, blobstorage/, mail-out/,
                  tmp_uploads/, log/ — propriété exclusive du service
      etc/        production.ini, production-system.ini,
                  zeo-modern.conf, zodb-modern.conf — hors git, 0640
      backups/    sauvegardes repozo

Les ini livrés référencent `%(here)s/../var` et les conf ZODB/ZEO
`$INSTANCE = .` : avec `WorkingDirectory=/srv/kuneagi` dans les
unités, tout se résout sans modification.

## Installation

    # 1. Le compte et l'arborescence (root)
    useradd --system --home-dir /srv/kuneagi --create-home \
            --shell /usr/sbin/nologin kuneagi
    install -d -o kuneagi -g kuneagi -m 750 \
            /srv/kuneagi/{app,var,etc,backups}

    # 2. Le code, à la tête épinglée (en tant que kuneagi)
    sudo -u kuneagi git clone https://github.com/michaellaunay/KuneAgi.git \
            /srv/kuneagi/app
    sudo -u kuneagi git -C /srv/kuneagi/app reset --hard <SHA_ÉPINGLÉ>
    sudo -u kuneagi bash -c 'cd /srv/kuneagi/app && SIBLINGS=0 bash tools/bootstrap-modern.sh'

    #    (bootstrap construit app/.venv312 depuis pyproject.toml +
    #    uv.lock : le commit KuneAgi épinglé fixe toutes les
    #    dépendances, commits git du trio compris. Il utilise uv, et en
    #    installe une copie privée dans app/.uv/ si l'hôte n'en a pas.
    #    SIBLINGS=0 = strictement les commits verrouillés.)

    # 3. Les données et la configuration (depuis la livraison de
    #    migration kuneagi-migre-YYYYMMDD : son var/ et son etc/
    #    se déposent tels quels)
    tar xzf kuneagi-migre-YYYYMMDD.tar.gz
    cp -a kuneagi-migre-YYYYMMDD/var/. /srv/kuneagi/var/
    cp -a kuneagi-migre-YYYYMMDD/etc/. /srv/kuneagi/etc/
    chown -R kuneagi:kuneagi /srv/kuneagi/var /srv/kuneagi/etc
    chmod 640 /srv/kuneagi/etc/*.ini

    # 4. systemd (root)
    cp /srv/kuneagi/app/deploy/systemd/*.service /etc/systemd/system/
    systemctl daemon-reload

## Deux topologies

**A. Simple (petite instance, un seul processus).** Le processus
système sert aussi le web et porte le réacteur ; `zodbconn.uri` reste
en `file://` (tel que livré). Un seul processus à la fois sur un
FileStorage.

    systemctl enable --now kuneagi-system

> **Dépannage — verrou tenu au démarrage.** `LockError` sur
> `Data.fs.lock` en boucle = un autre processus tient la base
> (`fuser -v var/filestorage/Data.fs` le nomme). Un FileStorage
> n'admet qu'un processus : en topologie A, ZEO et le web doivent
> être arrêtés (`systemctl mask kuneagi-zeo` interdit toute
> résurrection par dépendance ; `unmask` le jour de la topologie
> B). Ne supprimez jamais le `.lock` : il meurt avec son
> détenteur.

**B. Fidèle au legacy (ZEO + web + système).** Passer `zodbconn.uri`
à `zconfig://%(here)s/zodb-modern.conf#main` dans **les deux** ini,
puis :

    systemctl enable --now kuneagi-zeo kuneagi-web kuneagi-system

Le web (port 6543, plusieurs threads) ne porte pas le réacteur ; le
système (port 5002, un seul worker) le porte — c'est l'architecture
d'époque, débarrassée de la couche de chiffrement passe-plat.

## Cohabitation avec l'ancienne pile (jusqu'à la bascule)

Le conteneur legacy tourne en réseau hôte : il tient déjà, sur le
loopback, le port **5002** (son processus système) et le socket du
réacteur **12345**. Tant qu'il vit — et il doit vivre jusqu'à la
victoire, c'est le rollback — la pile moderne prend des ports à
elle :

    # port waitress du processus système : 5003
    sed -i 's/^listen = 127.0.0.1:5002/listen = 127.0.0.1:5003/' \
        etc/production-system.ini
    # socket du réacteur : 12346 (drop-in, survit aux mises à jour d'unités)
    # — sur les DEUX unités : le système y écoute, le web y pousse
    for unit in kuneagi-system kuneagi-web; do
        mkdir -p /etc/systemd/system/$unit.service.d
        printf '[Service]\nEnvironment=DACE_SOCKET_URL=tcp://127.0.0.1:12346\n' \
            > /etc/systemd/system/$unit.service.d/cohabitation.conf
    done
    systemctl daemon-reload

(`DACE_SOCKET_URL` exige dace au niveau du correctif « socket
surchargeable ».) Les workers web sont des *clients* du réacteur :
chaque minuterie créée par une action à l'écran y est poussée. Sans
la variable ils visent 12345 — le réacteur de l'ancienne pile, qui
recevrait les minuteries de la nouvelle. Contrôle :
`systemctl show -p Environment kuneagi-web kuneagi-system` doit
donner deux fois la même adresse. **Cette commande montre la
configuration, pas le processus** : après un `daemon-reload`, une
unité déjà lancée garde l'ancienne socket jusqu'à son redémarrage.
Poser les deux drop-in avant le premier démarrage ; sinon
`systemctl try-restart kuneagi-system kuneagi-web`, et seulement
ensuite vérifier une minuterie (`ss -ltnp | grep 12346` montre le
réacteur à l'écoute). Après la victoire, gardez ces ports — ils sont
désormais ceux de la maison. La cible du frontal dépend de la
topologie : voir « Premier démarrage et bascule ».

### Le raccourcisseur d'URL remplacé

Le bloc nginx `/urlmetadata/` servait le service de 2016 vivant
dans le conteneur legacy (port 5123). Son successeur
([michaellaunay/urlshortener](https://github.com/michaellaunay/urlshortener),
Pyramid 2, mêmes routes et même alphabet — les codes de 2016
survivent) se déploie en autonome sur le même motif que KuneAgi :
compte `urlshortener`, `/srv/urlshortener/{app,var,etc}`, unité
`deploy/systemd/urlshortener.service` de son dépôt, port **5124**
en cohabitation (le legacy tient 5123), import de l'ancienne base
par `python -m urlshortener.tools.import_legacy`.

Trois points avant de couper l'ancien service :

- **URL publique.** Régler `urlshortener.base_url` (ou
  `URLSHORTENER_BASE_URL`) sur l'URL publique complète, préfixe nginx
  compris et barre finale incluse : `https://<domaine>/urlmetadata/`.
  Le défaut pointe ailleurs : les nouveaux liens courts seraient
  fabriqués sur une adresse qui ne répond pas.
- **Bilan de l'import.** Lancer d'abord avec `--dry-run` et lire le
  rapport : l'importateur *refuse* certaines lignes de 2016 (code
  illégal ou réservé, schéma non autorisé, caractères de contrôle…)
  au lieu de les altérer. Chaque ligne refusée est un lien qui
  mourra : décider au cas par cas.
- **Résolution.** Vérifier sur 5124 que quelques codes existants
  (anciens et récents) redirigent bien, avant de toucher nginx.

- **Derniers liens.** Tout code créé sur l'ancien service après la
  copie de sa base manquera au nouveau. Juste avant la bascule :
  geler les créations côté legacy, recopier la base, **rejouer
  l'import** sur cette copie finale (il est idempotent : les codes
  déjà présents sont comptés `skipped_existing`), puis changer
  l'upstream.

La bascule est alors l'upstream nginx `urlmetadataws` :
`127.0.0.1:5123` → `127.0.0.1:5124`, et l'extinction du conteneur
legacy ne dépend plus de lui.

## Premier démarrage et bascule

Les ini livrés sont en **profil réveil** (`novaideo.mail_debug =
true` : tout courrier sortant tombe dans `var/mail-out/`). Contrôler
les journaux (`journalctl -u kuneagi-system -f` — le réarmement des
minuteries se voit à INFO) et `var/mail-out/`, puis dérouler la
bascule du runbook (`docs/fr/production-migration.md`, §6) :
`novaideo.mail_debug = false`, SMTP réel, service SMS réel — dans
`production.ini` **et** `production-system.ini` (c'est le processus
système qui envoie les courriels des minuteries) —,
`systemctl try-restart kuneagi-system kuneagi-web` (les seules
unités actives : en topologie A le web doit rester arrêté), fumée
web et système, DNS.

En frontal : nginx (ou varnish) porte le TLS ; waitress lit les
en-têtes `X-Forwarded-*`. **La cible du proxy dépend de la
topologie** — en A, `kuneagi-web` est arrêté et rien n'écoute sur
6543 (y pointer nginx = 502) :

| Topologie | Qui sert le site | Cible du frontal (cohabitation) | Cible du frontal (legacy éteint, ports d'origine) |
|---|---|---|---|
| **A** (processus système seul) | `kuneagi-system` | `127.0.0.1:5003` | `127.0.0.1:5002` |
| **B** (ZEO + web + système) | `kuneagi-web` | `127.0.0.1:6543` | `127.0.0.1:6543` |

Avant de toucher au DNS, prouver la chaîne complète **à travers le
frontal**, depuis le serveur :

    ss -ltnp | grep -E ':(5002|5003|6543)\b'      # qui écoute vraiment
    curl -sS -o /dev/null -w '%{http_code}\n' \
        --resolve <domaine>:443:127.0.0.1 https://<domaine>/@@login

Attendu : `200`. Un `502` = le frontal vise un port sans service.

**Un `200` ne suffit pas pendant la cohabitation** : l'ancienne
application sert elle aussi `/@@login`, et un frontal resté sur
l'ancienne instance satisfait ce contrôle. Il faut lire, pour cette
requête précise, l'upstream réellement contacté. Le journal d'accès
nginx par défaut ne le donne pas ; l'ajouter (contexte `http` pour le
format, bloc `server` du site pour le journal), puis
`nginx -t && systemctl reload nginx` :

    log_format upstream '$time_local "$request" $status -> $upstream_addr';
    access_log /var/log/nginx/kuneagi-upstream.log upstream;

Rejouer la sonde **avec un identifiant unique**, et lire la ligne de
*cette* requête — jamais la dernière du journal : le frontal sert
aussi `/urlmetadata/` et le trafic réel, qui s'intercalent dans la
même seconde.

    probe="probe-$(date +%s)-$RANDOM"
    curl -sS -o /dev/null -w '%{http_code}\n' \
        --resolve <domaine>:443:127.0.0.1 "https://<domaine>/@@login?probe=$probe"
    grep -F "probe=$probe" /var/log/nginx/kuneagi-upstream.log

Une seule ligne doit sortir, avec le statut `200` et, en fin de
ligne, `-> 127.0.0.1:5003` en topologie A (cohabitation) ou
`-> 127.0.0.1:6543` en topologie B. Aucune ligne = la sonde n'est pas
passée par ce frontal ; toute autre adresse (le port de l'ancienne
pile) = le frontal n'a pas basculé. Dans les deux cas, ne pas toucher
au DNS.

## Exploitation

- **Journaux** : `journalctl -u kuneagi-web -u kuneagi-system`.
- **Mise à jour du code** :

      sudo -u kuneagi git -C /srv/kuneagi/app fetch origin
      sudo -u kuneagi git -C /srv/kuneagi/app reset --hard <NOUVEAU_SHA>
      sudo -u kuneagi bash -c 'cd /srv/kuneagi/app && SIBLINGS=0 bash tools/bootstrap-modern.sh'
      systemctl try-restart kuneagi-zeo
      systemctl try-restart kuneagi-system kuneagi-web

  Le serveur ZEO **d'abord**, ses clients ensuite : `runzeo` tourne
  dans le même environnement, et sans redémarrage il resterait sur
  l'ancienne version du code (la mise à jour de décembre fait passer
  ZEO de 6.2 à 6.3) face à des clients neufs. En topologie A l'unité
  est inactive et la ligne ne fait rien. Contrôle :
  `systemctl show -p ActiveEnterTimestamp kuneagi-zeo kuneagi-web kuneagi-system`.

  `try-restart` et non `restart` : il ne relance que les unités
  actives. En topologie A, `restart` démarrerait le web à côté du
  processus système — deux processus sur un FileStorage, `LockError`.

- **Sauvegardes** (quotidien, cron ou timer systemd, compte kuneagi) :

      /srv/kuneagi/app/.venv312/bin/repozo -B -z \
          -r /srv/kuneagi/backups \
          -f /srv/kuneagi/var/filestorage/Data.fs

- **Durcissement** : les unités posent `NoNewPrivileges`,
  `PrivateTmp`, `ProtectSystem=strict`, `ProtectHome` et n'autorisent
  l'écriture que sur `/srv/kuneagi/var`.

## Note Docker

L'image legacy (`ecreall/kuneagi:master`, Python 3.6) est retirée du
service. Une image moderne reste un chantier ouvert (phase 5) ; ce
déploiement bare-metal + systemd est la voie de référence
aujourd'hui.
