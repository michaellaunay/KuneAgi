# Connecteur Keycloak : les membres lisent, les Coopérateurs contribuent

*English version: [`../en/sso-keycloak.md`](../en/sso-keycloak.md).*

KuneAgi délègue l'authentification à un serveur Keycloak par OpenID
Connect standard. C'est le compagnon d'un déploiement AlirPunkto :
AlirPunkto crée les membres de la coopérative dans l'annuaire LDAP,
Keycloak fédère cet annuaire, et KuneAgi accueille les membres sans
second compte ni second mot de passe — **tous pour lire, les
Coopérateurs de plein droit pour contribuer**.

## Deux niveaux : lire, contribuer

AlirPunkto range chaque membre dans des *groupes dynamiques* de
l'annuaire, recalculés à chaque événement et chaque jour :

- `communityMembersGroup` contient **tout membre actif**, ordinaire
  ou Coopérateur ;
- `cooperatorsGroup` contient en plus exactement les **Coopérateurs
  en règle** : parts sociales détenues, contribution annuelle valide,
  aucune sanction. Un Coopérateur dont la contribution arrive à
  échéance en sort et y revient dès qu'il régularise.

Le connecteur lit ces appartenances dans les revendications Keycloak
et en tire deux niveaux distincts :

    oidc_sso.required_claim = groups
    oidc_sso.required_values = communityMembersGroup
    oidc_sso.participant_values = cooperatorsGroup

- `required_values` est **la porte** : qui peut se connecter, donc
  lire ce que le site réserve à ses membres ;
- `participant_values` est **le droit de contribuer** : créer une
  idée, commenter, soutenir, voter, rejoindre un groupe de travail…
  Un compte connecté sans ce droit est un **lecteur**.

| Situation du membre | Sur KuneAgi |
|---|---|
| Hors de la communauté (candidat non admis, compte étranger) | refusé à la porte, aucun compte créé |
| Membre ordinaire | connecté en **lecture seule** ; un bandeau le lui dit, avec `denied_url` |
| Coopérateur en règle | connecté, contribue |
| Membre ordinaire devenu Coopérateur | même compte, le droit d'écrire arrive à la connexion suivante |
| Coopérateur qui perd le statut | même compte, redevient lecteur ; ses contributions restent, signées de lui |
| Membre qui quitte la communauté | refusé à la porte ; toutes ses sessions et son jeton d'API sont fermés à la requête suivante |

### Ce qu'un lecteur peut faire

Consulter (toutes les vues), chercher, écrire au contact du site,
gérer sa session, et ce qu'un visiteur anonyme peut faire de la
lettre d'information. **Rien d'autre.**

Le refus n'est pas un bouton masqué : il est posé là où **chaque
action** est validée (`novaideo/participation.py`), si bien qu'il
vaut pour une page, un envoi de formulaire, un appel AJAX, une
mutation GraphQL ou un jeton d'API. Refuser est la règle par défaut :
une action n'est ouverte aux lecteurs que si elle figure dans la
liste `READER_ACTIONS` ou si c'est une vue de consultation (`See…`) ;
une action ajoutée demain leur est donc fermée tant que personne
n'en décide autrement.

Les rôles ne bougent pas. Tout compte admis porte `Member`, que
l'application lit pour montrer les contenus réservés aux membres ;
les rôles locaux (`Owner` d'une idée, `Participant` d'un groupe de
travail…) restent, et sont retrouvés intacts le jour où le droit
revient.

### Une seule règle pour tous les comptes

Dès que `participant_values` est renseigné, **le droit de contribuer
exige une preuve Keycloak fraîche**, quel que soit le chemin :

- un **compte local jamais lié au SSO** (compte historique,
  inscription locale si elle est ouverte, invitation) est lui aussi
  lecteur, jusqu'à ce que son titulaire entre par le bouton SSO en
  Coopérateur — son compte est alors repris (voir *Identité*) ;
- une **session ouverte** ou un **jeton d'API** suit le statut du
  compte, pas celui du jour où il a été ouvert ;
- les **administrateurs du site** (`SiteAdmin`) sont exemptés.

`oidc_sso.local_participation = true` rend le droit aux comptes
locaux non liés. C'est un interrupteur de transition (laisser aux
membres historiques le temps de passer une première fois par le
SSO) : tant qu'il est actif, un compte local contribue sans aucune
preuve, et un avertissement le rappelle au démarrage.

Sans `participant_values`, il n'y a qu'un niveau : quiconque se
connecte contribue. Sans `required_values`, la porte est ouverte à
tout le realm. Les deux cas sont signalés au démarrage.

## Côté Keycloak

Dans le realm qui porte les membres, créer un client :

- **Client ID** : `kuneagi` (ou autre — refléter dans le ini)
- **Client authentication** : activée (client confidentiel) ; noter
  le secret
- **Flux** : *Standard flow* seul (code d'autorisation)
- **PKCE** : *Proof Key for Code Exchange Code Challenge Method* =
  `S256` (le connecteur l'envoie toujours)
- **Valid redirect URI** : `https://<votre-kuneagi>/oidcsso/callback`
- **Scopes** : les défauts suffisent ; garder `email` et `profile`

Deux réglages portent les deux niveaux :

1. **Un mapper d'appartenance aux groupes sur le client** (*Client
   scopes → kuneagi-dedicated → Add mapper → Group Membership*) :
   *Token Claim Name* = `groups`, *Add to userinfo* activé (ID token
   ou access token conviennent aussi : le connecteur lit les trois).
   *Full group path* peut rester activé : `/cooperatorsGroup` et
   `cooperatorsGroup` sont reconnus tous deux. Le jeton doit porter
   **les deux** groupes (`communityMembersGroup` et
   `cooperatorsGroup`) : ne pas filtrer le mapper. Les groupes eux-mêmes
   viennent de l'annuaire par le mapper de groupes de la fédération
   LDAP, celui qu'utilisent déjà les autres applications.
2. **L'adresse de courriel tenue pour vérifiée** : dans la fédération
   LDAP, activer *Trust Email* (AlirPunkto a vérifié l'adresse à
   l'inscription). Ce n'est requis que pour **reprendre un compte
   KuneAgi préexistant** de même adresse ; les nouveaux comptes n'en
   dépendent pas. Sans lui, les membres historiques ne retrouvent
   pas leur compte, et restent donc lecteurs.

Avec des membres AlirPunkto fédérés depuis LDAP, le
`preferred_username` de Keycloak est le **pseudonyme** du membre (le
`cn` LDAP écrit par AlirPunkto) : KuneAgi le reprend, et le membre
garde le même nom public dans les deux applications. Une adresse de
courriel est requise — les comptes qui n'en ont pas sont refusés.

Fraîcheur : Keycloak reflète l'annuaire paresseusement. AlirPunkto
lui demande une synchronisation à chaque écriture qui change un
groupe (son module `keycloak_sync`) ; le client AlirPunkto doit pour
cela porter les rôles `view-realm` et `manage-users`. Sans eux, un
changement de statut n'atteint KuneAgi qu'à la prochaine
authentification Keycloak du membre.

## Côté KuneAgi

Ajouter à la section `[app:main]` **des deux** ini de déploiement
(`production.ini` et `production-system.ini`) :

    oidc_sso.issuer = https://keycloak.example.org/realms/monrealm
    oidc_sso.client_id = kuneagi
    oidc_sso.client_secret = <secret du client>
    oidc_sso.required_claim = groups
    oidc_sso.required_values = communityMembersGroup
    oidc_sso.participant_values = cooperatorsGroup
    oidc_sso.denied_url = https://<votre-alirpunkto>/
    oidc_sso.button_title = Cosmopolitical

| Clé | Défaut | Rôle |
|---|---|---|
| `issuer`, `client_id`, `client_secret` | — | les trois requises ; sans elles le greffon est inerte |
| `required_claim` | `groups` | revendication lue ; un chemin pointé (`realm_access.roles`) descend dans les rôles |
| `required_values` | (vide : porte ouverte) | qui peut se connecter et lire ; valeurs séparées par des virgules ou des espaces, une seule suffit |
| `participant_values` | (vide : tous contribuent) | qui peut contribuer ; même syntaxe, même revendication |
| `local_participation` | `false` | rend le droit de contribuer aux comptes locaux non liés (transition) |
| `denied_url` | — | adresse ajoutée au message de refus et au bandeau du lecteur (où devenir membre, Coopérateur, où régulariser) |
| `recheck_after` | `86400` | durée de validité d'une preuve, en secondes ; `0` = illimitée |
| `require_verified_email` | `true` | exige `email_verified` pour reprendre un compte préexistant |
| `local_login` | `false` | laisse le formulaire à mot de passe aux comptes liés au SSO |
| `provision` | `true` | crée le compte à la première venue |
| `button_title` | `Keycloak` | libellé du bouton de la page de connexion |
| `scope` | `openid profile email` | portées demandées |
| `verify_tls`, `timeout` | `true`, `10` | appels serveur à serveur ; ne jamais couper `verify_tls` en production |

Non configuré, le greffon est inerte : aucune route, aucun bouton,
rien ne change. Configuré, la page de connexion gagne un bouton
« Se connecter avec … » et deux routes anonymes s'éveillent :
`/oidcsso/login` et `/oidcsso/callback`.

## Côté AlirPunkto

Le catalogue d'applications d'AlirPunkto porte déjà l'entrée de la
plateforme délibérative, masquée tant que son URL est vide. Lui
donner **l'URL d'entrée SSO** de KuneAgi, et l'ouvrir aux **deux
publics** — le réglage livré, `cooperator`, cacherait le lien aux
membres ordinaires, qui ont pourtant le droit de lire :

    applications.deliberative.url = https://<votre-kuneagi>/oidcsso/login
    applications.deliberative.audience = all

Un membre connecté à AlirPunkto arrive alors sur KuneAgi déjà
authentifié, sans rien saisir. C'est KuneAgi, et lui seul, qui
décide ensuite de ce que le compte peut faire.

## Ce que fait une connexion

1. **Aller-retour** : `state` anti-CSRF, `nonce` anti-rejeu et
   vérificateur PKCE à usage unique, valables dix minutes.
2. **Validation** : revendications du jeton d'identité (`iss`,
   `aud`, `exp`, `nonce`), sujet recoupé avec le point UserInfo.
3. **Statut d'abord** : dès que les groupes sont connus, un droit
   que Keycloak n'atteste plus (lire, contribuer) est retiré du
   compte déjà lié — avant tout autre contrôle, de sorte qu'une
   connexion interrompue plus loin (adresse absente, compte
   désactivé) ne laisse pas l'ancien droit en place.
   **Porte** ensuite : sans l'appartenance requise, refus, et la
   session de ce navigateur est fermée.
4. **Identité** : le compte est retrouvé par le **sujet OpenID
   Connect** (`sub`), mémorisé sur la Personne. Un changement
   d'adresse dans AlirPunkto est donc suivi (l'adresse KuneAgi est
   mise à jour) au lieu de créer un doublon. À défaut, un compte
   préexistant de même adresse est repris, une seule fois, si
   l'adresse est vérifiée. La correspondance porte sur le **champ
   courriel** des comptes, casse ignorée, et doit être **unique** :
   un pseudonyme qui aurait la forme de l'adresse ne compte pas, et
   si deux comptes portent l'adresse aucun n'est repris (la connexion
   est refusée, à l'administrateur de fusionner). Une adresse déjà
   liée à une autre identité est refusée. Un compte déjà lié est
   reconnu même si la réponse ne porte pas d'adresse ; une première
   venue sans adresse est refusée. Sinon le compte est créé exactement comme
   le ferait `ConfirmRegistration` : sous `principals['users']`,
   nommage pseudonyme-d'abord, rôles `Member` et `Owner` de
   lui-même, état `active`, mot de passe local aléatoire.
5. **Statut** : le droit de contribuer constaté est inscrit sur le
   compte, avec la date de la preuve. Il vaut dès cet instant pour
   toutes les sessions du compte, dans les deux sens.
6. **Connexion** : comme le formulaire, avec retour à la page
   demandée — jamais hors du site.

Les membres désactivés par un administrateur le restent : le SSO
respecte la même porte que le formulaire (état `active` ou
`SiteAdmin`).

## Une seule porte pour les comptes liés

Un compte lié au SSO ne passe plus par un mot de passe, ni sur le
formulaire web ni sur la connexion JSON de l'API (`@@json_login`) :
sans cela, une réinitialisation de mot de passe par courriel
contournerait Keycloak. Le formulaire le refuse en désignant le
bouton. Les administrateurs du site (`SiteAdmin`) gardent le
formulaire — aucun verrouillage si Keycloak tombe.
`oidc_sso.local_login = true` rouvre le mot de passe à tous.

## Durée d'une preuve

Le statut est constaté à la connexion. Pour qu'il ne survive pas
indéfiniment à un changement, une preuve ne vaut que `recheck_after`
secondes :

| Âge de la dernière preuve | Chargement de page | Formulaire, AJAX, API |
|---|---|---|
| jusqu'à `recheck_after` | servi selon le statut | servi selon le statut |
| au-delà | renvoyé par Keycloak, sans rien voir tant que la session Keycloak dure | servi **en lecteur** : rien ne s'écrit |
| au-delà de deux fois | idem | refusé ; un jeton d'API cesse de fonctionner jusqu'à la prochaine connexion SSO |

Un changement de statut **constaté** n'attend pas ce délai : il
s'applique à l'instant à toutes les sessions. En particulier, un
départ de la communauté constaté par Keycloak ferme chaque session
et chaque jeton à sa requête suivante, même avec
`recheck_after = 0`. Le délai ne borne que
le cas où le membre ne repasse jamais par Keycloak. Les
administrateurs et les comptes locaux ne sont pas concernés par le
renvoi.

Le délai par défaut, un jour, correspond au balayage quotidien
d'AlirPunkto ; le raccourcir resserre la fenêtre au prix
d'allers-retours plus fréquents.

## Jeton d'API d'un compte lié

Le titulaire d'un compte lié ne connaît pas son mot de passe local
(aléatoire à la création). Sa page « Jeton d'API » propose donc de
**confirmer son identité par le SSO** — à tout compte lié, y compris
un administrateur ou lorsque `local_login` est actif (le champ mot
de passe reste alors proposé en plus) :

- Keycloak redemande l'authentification (`prompt=login`,
  `max_age=0`) ;
- KuneAgi exige que celle-ci (`auth_time`) soit **postérieure au
  départ de la demande**, à trente secondes d'écart d'horloge près :
  une session Keycloak simplement mémorisée ne suffit pas ;
- le jeton peut être généré jusqu'à **cinq minutes après
  l'authentification elle-même** — une seule échéance, le temps
  passé chez Keycloak est décompté ;
- la confirmation vaut **une fois**. Elle est inscrite sur le compte
  en base et consommée dans la transaction qui écrit le jeton : deux
  demandes simultanées entrent en conflit, la seconde est rejouée et
  la trouve consommée ;
- seul le navigateur qui a confirmé la consomme : un ancien
  formulaire envoyé depuis un autre appareil est refusé sans annuler
  la confirmation en cours.

Les comptes locaux gardent la saisie du mot de passe.

L'en-tête `X-Api-Key` est vérifié par GraphQL dès qu'il est
présenté, site public ou non : il désigne le compte pour lequel
l'appel s'exécute, et une clé inconnue, révoquée, périmée **ou
vide** reçoit un 401 au lieu d'être servie en anonyme ou sous
l'identité d'un cookie présent.

Pour un client web d'une autre origine, la requête préalable
`OPTIONS` reçoit sa réponse avant tout contrôle de clé, site privé
compris, et autorise l'en-tête `X-Api-Key`.
`graphql.cors_origins` (dans `[app:main]`) liste les origines
admises, séparées par des espaces ; par défaut `*`, le comportement
historique. La clé est un en-tête explicite, jamais envoyé
spontanément par un navigateur : l'autoriser ne prête pas la session
à cookie d'un visiteur à un autre site.

## Scrutins

Les électeurs tirés au sort (modération des idées, des propositions,
des signalements, des inscriptions) le sont parmi les comptes qui
**détiennent le droit de contribuer**. Un Coopérateur dont la preuve
a expiré reste éligible au tirage ; un lecteur ne l'est pas.

**Être tiré au sort n'est pas voter.** Déposer un bulletin demande
en plus une preuve à jour (`oidc_sso.recheck_after`). Une session
ordinaire est renvoyée d'elle-même vers Keycloak quand sa preuve
expire ; celle d'un administrateur du site ne l'est pas, pour qu'il
ne soit jamais enfermé dehors. Un administrateur Coopérateur dont la
preuve a expiré ne voit donc plus l'action de vote : il se reconnecte
par le bouton SSO pour la retrouver.

La règle vaut pour **tous les scrutins**, pas seulement ceux à
tirage au sort : le collège d'un groupe de travail (admission,
exclusion, publication, amendements) ne retient que ses membres
Coopérateurs, et le vote lui-même est refusé à qui ne l'est pas ou
plus, administrateur du site compris. Une demande d'admission à un
groupe dont aucun membre ne peut voter est acceptée, comme pour un
groupe vide. L'auteur qui publie sa proposition garde ce droit sans
être Coopérateur (un administrateur du site, par exemple), mais ses
deux votes initiaux — durée du cycle, publication — ne sont inscrits
dans les urnes que s'il peut voter. Il en va de même de la notation
des membres d'un groupe de travail. Une proposition soumise à
modération avant cette version, et décidée après, est publiée sans
ces deux votes : le droit de l'auteur au jour de la soumission n'a
pas été noté.

**Sans électeur, pas de décision.** À la mise en service, ce vivier
peut être vide ou presque : tant que peu de Coopérateurs ont lié
leur compte, le tirage ne trouve personne (l'auteur d'un contenu
n'est jamais son propre électeur). Un administrateur du site garde
tous ses pouvoirs d'administration sans être Coopérateur, mais il
n'entre dans le vivier qu'à ce titre, comme tout le monde. L'auteur
anonyme d'un contenu est écarté du tirage comme un auteur nommé,
sans que son anonymat à l'écran soit levé. Dès que le
connecteur est configuré, KuneAgi ne tranche plus d'office dans ce
cas : le dossier **reste en attente**, dans l'état où il attendrait
son scrutin.

| Dossier | Sans le connecteur (historique) | Avec le connecteur |
|---|---|---|
| idée soumise à modération | publiée d'office | reste « soumise » |
| proposition soumise à modération | publiée d'office | reste « soumise » |
| inscription modérée | acceptée d'office | reste en attente |
| contenu signalé | signalement classé sans vote | reste signalé |

Le scrutin démarre de lui-même **à la connexion SSO du prochain
Coopérateur** qui peut voter : les dossiers en attente sont alors
repris un par un, et leurs auteurs reçoivent le message habituel
d'ouverture du scrutin. Un nouveau signalement sur un contenu déjà
en attente retente aussi le tirage. Chaque mise en attente est
consignée dans le journal de l'application (`moderation: no elector
available…`).

Un dossier est inscrit dans la file **avant** le démarrage de son
scrutin et n'en sort qu'une fois le scrutin démarré. Si le démarrage
échoue — même avec des électeurs disponibles —, ce qui avait été
créé est défait (urne, processus, rôle des électeurs désignés pour
ce scrutin seulement) et le dossier attend la connexion suivante
(`moderation: the ballot … could not start`).

Si le serveur est arrêté pendant le démarrage, il peut rester un
scrutin où personne ne peut voter (pas d'urne, ou pas de processus
de vote). Un dossier ne quitte donc la file que si son scrutin est
**utilisable** ; sinon ce reste est retiré à la connexion suivante
(`moderation: removing the unusable … ballot`) et le scrutin est
relancé.

Entre-temps, les recours existants restent ouverts : un modérateur
peut archiver une idée soumise, un administrateur du site supprimer
une inscription. Il n'existe pas d'écran pour publier ou accepter
d'autorité un dossier en attente (voir *Limites actuelles*).

**Garder `oidc_sso.local_participation = false`.** Le passer à
`true` pour remplir le vivier rendrait aussi aux comptes locaux non
liés le droit de publier et de voter, sans que leur qualité de
Coopérateur ait été vérifiée.

## Notes de sécurité

Le jeton d'identité arrive en direct du point token sur TLS vérifié
avec authentification du client — le seul flux où OpenID Connect
Core (§3.1.3.7.6) permet au canal TLS de tenir lieu de vérification
locale de signature ; sa signature n'est pas vérifiée localement.
`verify_tls = false` annule cette justification (un avertissement le
dit au démarrage). Garder le secret client hors du dépôt.

## Limites actuelles

- La déconnexion reste locale : quitter KuneAgi ne ferme pas la
  session Keycloak.
- Deux niveaux seulement : les rôles Keycloak ne sont pas traduits
  en rôles KuneAgi (modérateur, examinateur…), qui restent attribués
  par un administrateur du site. Un modérateur doit être Coopérateur
  pour exercer.
- Un lecteur ne modifie pas son profil KuneAgi et ne tient pas de
  favoris : lecture stricte.
- Les traitements automatiques (échéances, clôture des scrutins)
  continuent pour les contenus d'un membre devenu lecteur ; lui-même
  n'y vote plus. Un électeur déjà désigné qui devient lecteur, ou un
  membre d'un groupe de travail devenu lecteur, reste compté dans
  ses scrutins en cours : la clôture anticipée l'attend, l'échéance
  la remplace.
- Un dossier en attente d'électeurs (voir *Scrutins*) n'a pas
  d'écran de décision administrative : il attend la connexion d'un
  Coopérateur. Si le site ne compte durablement qu'un seul
  Coopérateur, ses propres contenus modérés ne sortiront pas de
  l'attente.
- Le pseudonyme et le nom sont repris à la création du compte et ne
  sont pas resynchronisés ensuite ; l'adresse l'est.
- Un changement de statut qu'aucune connexion ne vient constater
  n'est appliqué qu'à l'expiration de la preuve (`recheck_after`),
  et dépend de la fraîcheur de Keycloak.
