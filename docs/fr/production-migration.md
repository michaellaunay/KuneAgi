# Migration de production — runbook (pile moderne)

*Compagnon de la phase 3. Prérequis : la répétition de migration sur
copie réelle de production doit être PASSÉE — voir
[`m5-migration-rehearsal.md`](m5-migration-rehearsal.md). Version
anglaise : [`../en/production-migration.md`](../en/production-migration.md).*

Les artefacts d'appui référencés ici sont dans le dépôt :
[`etc/production-modern.ini.example`](../../etc/production-modern.ini.example)
(gabarit de configuration cible, profil de réveil inclus) et
`novaideo/utilities/dummy_sms.py` (le puits SMS).

## 0. Principes

- **L'instance source n'est jamais modifiée.** Chaque étape lit une
  copie ; le conteneur legacy continue de tourner jusqu'à la bascule
  finale, et reste le rollback jusqu'à sa mise hors service.
- **Le réacteur ne se réveille que contre des puits.** Dix ans de
  timers expirés VONT partir au premier boot : le profil de réveil
  écrit les mails sur disque et retient les SMS. Ne jamais booter une
  base migrée sur un profil mail réel en premier.
- **Observation en agrégats seulement** (comptes, états) : les données
  de production restent hors des terminaux, tickets et conversations.

## 1. Geler et extraire

1. Annoncer la fenêtre de maintenance ; arrêter les processus
   applicatifs legacy (ZEO peut rester pour l'extraction).
2. Ceinture et bretelles : sauvegarde `repozo` du `Data.fs` vivant.
3. Packer, puis copier `Data.fs` et `blobstorage/` vers l'hôte cible.
4. **Base chiffrée** (`cipher.encryptingstorage`) : produire la copie
   claire avec `tools/decrypt_copy.py` en client ZEO lecture seule sur
   la socket vivante — les clés ne quittent jamais l'hôte source.
   Procédure et pièges : voir le runbook de répétition.

## 2. Construire la cible

1. Cloner le quatuor côte à côte et amorcer :

   ```bash
   git clone git@github.com:michaellaunay/dace.git
   git clone git@github.com:michaellaunay/pontus.git
   git clone git@github.com:michaellaunay/daceui.git
   git clone git@github.com:michaellaunay/KuneAgi.git
   cd KuneAgi && SIBLINGS=0 tools/bootstrap-modern.sh
   ```

   `SIBLINGS=0` n'est pas optionnel ici : sans lui le script
   superpose les trois clones voisins en *editable* par-dessus les
   commits de `uv.lock`, et la cible n'est plus celle qui a été
   certifiée. (Les clones ne servent alors que de référence ; sur
   l'hôte cible, KuneAgi seul suffit.)

   **Épingler la cible.** Depuis décembre 2026, `uv.lock` épingle
   toute la pile, commits git du trio compris : consigner au journal
   de migration le commit KuneAgi (et, pour mémoire, les trois shas
   que porte `uv.lock`). Sur l'hôte cible, construire avec
   `SIBLINGS=0` (strictement les commits verrouillés). La
   construction n'est une cible valide que si les deux étages de CI
   sont verts à ce commit ET si la suite de caractérisation complète
   (290 tests, 239 + 51) passe localement sur la construction fraîche,
   en ses deux moitiés (les filtres `-m` exacts
   sont dans [`modern-harness.md`](modern-harness.md)). Cela prouve la
   cible AVANT toute donnée de production. Après le merge-back vers
   l'organisation `ecreall`, substituer les URLs `ecreall/...` — les
   histoires avancent en fast-forward, les arbres sont identiques.

2. `cp etc/production-modern.ini.example etc/production.ini`, puis
   éditer : secrets, URL publique, `mail.default_sender`, langues.
   Les deux secrets (`substanced.secret`, `novaideo.secret`) sont
   chacun une longue valeur aléatoire — `python3 -c "import secrets;
   print(secrets.token_urlsafe(48))"` — et les mêmes dans les deux
   fichiers ini : le site ne démarre pas sur le `CHANGE-ME` du
   gabarit, et signale à chaque démarrage un secret de moins de
   32 caractères. Ne pas reprendre les secrets de l'instance
   legacy : de nouveaux secrets déconnectent tous les navigateurs à
   la bascule, ce qui est voulu (une session d'avant est un pickle ;
   et si cette instance tournait sur les valeurs des ini versionnés,
   elles sont publiques). Garder
   `novaideo.secure_cookies = true` (le site est servi en HTTPS),
   ainsi que `novaideo.session_serializer = json` et
   `novaideo.auth_timeout` tels que le gabarit les pose : le témoin
   de session est écrit comme une donnée, le témoin
   d'authentification a une durée de vie
   ([`sso-keycloak.md`](sso-keycloak.md), *Côté KuneAgi*). Des
   fichiers ini écrits avant l'existence de ces lignes — ceux de
   l'archive d'août 2026 — ne les portent pas : vérifier, trois
   lignes par fichier, par
   `grep -n 'secure_cookies\|session_serializer\|auth_timeout' etc/production*.ini`.
   Garder `tm.annotate_user = false` (non optionnel sur la pile
   moderne) et garder pour l'instant le **bloc du profil de réveil**
   tel que livré (`novaideo.mail_debug = true` → `var/mail-out/`,
   `sms.service` → `DummySMSService`). Le processus système tourne
   sur une copie de ce fichier — le gabarit liste ses trois
   différences — et `etc/zeo-modern.conf` / `etc/zodb-modern.conf`
   servent la topologie ZEO.

## 3. Poser les données

Placer le `Data.fs` extrait (clair) sous `var/filestorage/` et les
blobs sous `var/blobstorage/` ; créer `var/mail-out/` et
`var/tmp_uploads/` ; vérifier propriétaire et permissions.

## 4. Réveil contrôlé

1. Premier boot sur le profil de réveil. Attendre le drainage des
   timers expirés par le réacteur : surveiller les logs et le
   **compte** des fichiers arrivant dans `var/mail-out/` (ne pas lire
   les corps), et les lignes de rétention du `DummySMSService`.
2. Dérouler les étapes d'évolution (équivalent `sdi evolve`) ; la
   répétition a montré une chaîne NO-OP sur cette base — tout autre
   résultat est un signal d'arrêt.
3. Optionnel : réindexation complète ; la référence de répétition est
   *comptes identiques sur les 61 index*.
4. Laisser l'instance atteindre la quiescence (mail-out cesse de
   croître).

## 5. Portes de vérification

- L'application boote et sert ; le login admin fonctionne — cette
  porte prouve aussi que les hachés de mots de passe D'ÉPOQUE
  (`$2a`, cryptacular) se vérifient sous la pile moderne : le
  correctif d'API mot de passe de la campagne honore les deux
  générations (compatibles bcrypt).
  Tester le login **à travers le frontal HTTPS** : avec
  `novaideo.secure_cookies = true`, un navigateur (ou `curl`) qui
  atteint l'instance en HTTP clair ne renvoie pas ses témoins, et la
  connexion semble réussir sans tenir. Derrière le frontal, rien
  d'autre n'est requis : l'application lit le témoin quel que soit
  le schéma qu'elle voit elle-même. Tant que l'instance n'est
  joignable qu'en HTTP clair, passer la ligne à `false` dans les
  deux fichiers — et la remettre à `true` avant l'ouverture.
- Le recensement en agrégats colle aux chiffres de répétition pour
  cette base (enregistrements, classes, zéro broken).
- Les requêtes de catalogue répondent ; les listes clés se rendent.
- Le volume de `var/mail-out/` est plausible, puis stable.

Une porte qui échoue → stop, investigation, et au besoin repli
(l'instance legacy est intacte).

## 6. Basculer sur le profil réel

1. Éditer **les deux** fichiers, `etc/production.ini` ET
   `etc/production-system.ini` : retirer/commenter le bloc de réveil —
   `novaideo.mail_debug = false` et les réglages SMTP réels, le
   service SMS réel remplace le puits. Le processus système est celui
   qui exécute les minuteries (alertes, lettre d'information,
   rappels) : oublié, il continue d'écrire ses courriels dans
   `var/mail-out/` et d'envoyer ses SMS au service factice, sans
   erreur visible. Contrôle :
   `grep -n 'mail_debug\|sms.service' etc/production*.ini`.
2. Redémarrer **ce qui tourne, et rien d'autre** :
   `systemctl try-restart kuneagi-system kuneagi-web` (`try-restart`
   ne touche que les unités actives). En topologie A seul
   `kuneagi-system` existe en service : un `restart` des deux
   *démarrerait* le web, et deux processus se disputeraient
   `Data.fs` (`LockError`). En topologie B, les deux redémarrent.
   Contrôle de fumée d'un mail sortant
   sur un compte maîtrisé, **côté web** (une action à l'écran) **et
   côté système** (un envoi déclenché par une minuterie — vérifier
   aussi que `var/mail-out/` ne grossit plus).
3. Pointer le frontal sur le port **de la topologie retenue**
   (A : celui de `kuneagi-system`, 5002 ou 5003 en cohabitation ;
   B : 6543 — tableau dans [`deployment.md`](deployment.md)) et
   vérifier un `200` par une requête HTTP à travers le frontal
   (`curl --resolve`, même section) **et**, dans le journal du
   frontal, que cette requête — retrouvée par son identifiant
   unique, non par la dernière ligne — est partie vers ce port : l'ancienne
   pile répond 200 elle aussi.
4. Alors seulement, basculer le DNS vers la nouvelle instance.

À l'activation du connecteur Keycloak
([`sso-keycloak.md`](sso-keycloak.md)), exécuter une fois le
contrôle `stranded` de sa section *Scrutins* : il liste les dossiers
modérés qu'un démarrage interrompu sous une version antérieure a
laissés en attente hors de la file. Mesuré sur l'archive d'août
2026 : aucun.

## 7. Rollback

Tant que la bascule n'est pas validée : rebasculer DNS/proxy vers
l'instance legacy — elle n'a jamais été écrite. Conserver la
sauvegarde repozo et les copies extraites jusqu'à ce que la nouvelle
instance ait survécu à son premier vrai cycle de production.

## 8. Jalon de version (après coup)

Survivre au premier vrai cycle de production EST l'événement de
version. Ensuite :

1. Taguer les quatre dépôts aux shas déployés :

   ```bash
   cd KuneAgi
   DRY_RUN=1 tools/tag-release.sh v2.0.0 <SHA_KUNEAGI>   # contrôles seuls
   tools/tag-release.sh v2.0.0 <SHA_KUNEAGI>
   ```

   `<SHA_KUNEAGI>` est le commit déployé
   (`git -C /srv/kuneagi/app rev-parse HEAD`). Le script tague le
   trio aux commits que `uv.lock` épingle **à ce commit** — jamais au
   `HEAD` des clones voisins, qui a pu avancer. Il ne pousse rien
   avant d'avoir validé les quatre cibles (un tag déjà présent, en
   local ou à distance, doit désigner la cible), s'arrête en erreur
   sur un push refusé ou un dépôt distant illisible, laisse en place
   un tag distant déjà posé sur la cible, puis relit les quatre tags
   distants. Tous ces contrôles portent sur chaque destination de
   *push* du dépôt distant (`pushurl` compris), et seul le tag de
   version est envoyé, quel que soit `push.followTags`. Le script
   désigne chaque destination par son numéro (« dépôt, destination
   N », N étant son rang dans
   `git remote get-url --push --all origin`), car une `pushurl` peut
   porter un jeton. Les erreurs de git, elles, peuvent afficher
   l'URL, avec les identifiants placés avant `@` masqués.
   **N'annoncer la version que sur sa dernière ligne** (« published
   on the four repositories ») et un code de sortie 0 ; après un
   échec, corriger et relancer (il est idempotent).

2. Exécuter les merge-backs vers l'organisation `ecreall` : simples
   pushes fast-forward pour les trois bibliothèques, coutures
   d'adoption (`-s ours`, tip historique en parent) pour KuneAgi et
   nova-ideo — une seule annonce cohérente pour les deux foyers.
