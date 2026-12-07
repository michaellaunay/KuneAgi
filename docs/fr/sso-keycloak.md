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
  lecteur, jusqu'à ce que son titulaire le lie à son identité de
  Coopérateur (voir *Un membre qui avait déjà un compte*) ;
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
   *Full group path* peut rester activé : un groupe de premier
   niveau arrive alors sous la forme `/cooperatorsGroup` et est
   reconnu comme `cooperatorsGroup`. La valeur est comparée en
   entier : un groupe placé plus bas dans l'arbre
   (`/guests/cooperatorsGroup`) est un autre groupe, à écrire en
   entier dans le ini si c'est lui qu'on vise. Le jeton doit porter
   **les deux** groupes (`communityMembersGroup` et
   `cooperatorsGroup`) : ne pas filtrer le mapper. Les groupes
   eux-mêmes viennent de l'annuaire par le mapper de groupes de la
   fédération LDAP, celui qu'utilisent déjà les autres applications.
2. **L'adresse de courriel, et le fait que Keycloak la tienne pour
   vérifiée** : dans la fédération LDAP, *Trust Email* fait annoncer
   par Keycloak toute adresse de l'annuaire comme vérifiée. KuneAgi
   n'en dépend plus pour rendre son compte à un membre historique
   (il le lie lui-même, voir *Un membre qui avait déjà un compte*) ;
   il ne lit `email_verified` que pour **proposer** un changement
   d'adresse, que le membre confirme ensuite ici (*L'adresse d'un
   compte*). Savoir ce que l'interrupteur affirme avant de
   l'activer : AlirPunkto confirme une nouvelle adresse par un
   message envoyé à l'adresse **d'avant**, si bien que l'annuaire
   peut porter une adresse dont le membre n'a jamais prouvé la
   maîtrise — c'est pourquoi un compte n'est pas remis ici sur la
   foi de son adresse (`adopt_by_email`, désactivé), et pourquoi une
   nouvelle adresse n'est pas davantage prise sur la parole de
   Keycloak.

Avec des membres AlirPunkto fédérés depuis LDAP, le
`preferred_username` de Keycloak est le **pseudonyme** du membre (le
`cn` LDAP écrit par AlirPunkto) : KuneAgi le reprend, et le membre
garde le même nom public dans les deux applications — sauf si
quelqu'un répond déjà ici à ce nom (un pseudonyme ou une adresse
avec lesquels on se connecte) : le compte est alors créé sans
pseudonyme, sous le prénom et le nom du membre.
`oidc_sso.pseudonym_claim` désigne une autre revendication, ou
`none`. Une adresse de courriel est requise — les comptes qui n'en
ont pas sont refusés.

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

Une ligne porte un réglage et rien après sa valeur : un fichier ini
n'a pas de commentaire en fin de ligne (`required_values =
communityMembersGroup # membres` ferait de `#` et de `membres` deux
groupes de plus). **Le site refuse de démarrer** sur une clé
`oidc_sso.*` qu'il ne connaît pas, sur une valeur qu'il ne sait pas
lire, sur une ou deux des trois clés requises, ou sur un niveau
renseigné alors que le connecteur ne l'est pas : le message nomme le
réglage. Une faute de frappe ne laisse plus une porte ouverte.

| Clé | Défaut | Rôle |
|---|---|---|
| `issuer`, `client_id`, `client_secret` | — | les trois requises ; sans elles le greffon est inerte. L'émetteur est une adresse `https` (`http` seulement pour un fournisseur sur la machine même) |
| `required_claim` | `groups` | revendication lue ; un chemin pointé (`realm_access.roles`) descend dans les rôles |
| `required_values` | (vide : porte ouverte) | qui peut se connecter et lire ; valeurs séparées par des virgules ou des espaces, une seule suffit ; la valeur est comparée en entier (voir *Côté Keycloak*) |
| `participant_values` | (vide : tous contribuent) | qui peut contribuer ; même syntaxe, même revendication |
| `local_participation` | `false` | rend le droit de contribuer aux comptes locaux non liés (transition) |
| `denied_url` | — | adresse ajoutée au message de refus et au bandeau du lecteur (où devenir membre, Coopérateur, où régulariser) |
| `recheck_after` | `86400` | durée de validité d'une preuve, en secondes ; `0` = illimitée |
| `adopt_by_email` | `false` | remet un compte préexistant à l'identité qui présente son adresse (voir *Un membre qui avait déjà un compte*) ; désactivé, son titulaire le lie |
| `require_verified_email` | `true` | exige `email_verified` avant de proposer un changement d'adresse à son titulaire (*L'adresse d'un compte*), et pour reprendre un compte là où `adopt_by_email` est actif |
| `pseudonym_claim` | `preferred_username` | revendication qui donne son nom public à un nouveau compte ; `none` : pas de pseudonyme |
| `local_login` | `false` | laisse le formulaire à mot de passe aux comptes liés au SSO |
| `provision` | `true` | crée le compte à la première venue |
| `button_title` | `Keycloak` | libellé du bouton de la page de connexion |
| `scope` | `openid profile email` | portées demandées |
| `verify_tls`, `timeout` | `true`, `10` | appels serveur à serveur ; ne jamais couper `verify_tls` en production |

Non configuré, le greffon est inerte : aucune route, aucun bouton,
rien ne change. Configuré, la page de connexion gagne un bouton
« Se connecter avec … » et deux routes anonymes s'éveillent :
`/oidcsso/login` et `/oidcsso/callback`.

Des réglages du site lui-même, dans la même section, portent tout
ce qui précède :

- `novaideo.secure_cookies = true` tient les témoins de session et
  d'authentification à l'écart du HTTP en clair — à poser partout où
  le site est servi en HTTPS. Dans tous les cas, aucun des deux n'est
  lisible par un script de la page.
- `novaideo.secret` et `substanced.secret` signent ces témoins : qui
  les connaît se connecte sous n'importe quel nom. Le site ne démarre
  pas sur le `CHANGE-ME` du fichier d'exemple, et signale à chaque
  démarrage un secret de moins de 32 caractères. Générer chacun par
  `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
- `novaideo.session_serializer = json` écrit le témoin de session
  comme une donnée. Sans cette ligne c'est un pickle (Pyramid 1.x),
  et lire un pickle, c'est l'exécuter : qui apprendrait
  `novaideo.secret` ne se contenterait pas de forger une session, il
  exécuterait du code sur le serveur. Le site le dit à chaque
  démarrage tant que la ligne est absente.
- `novaideo.auth_timeout = 86400` donne une durée de vie au témoin
  d'authentification : ce nombre de secondes sans usage (soixante au
  moins). Utilisé, il est renouvelé au bout d'un dixième de ce
  temps. Sans cette ligne le témoin n'en a pas : sa copie ouvre le
  compte aussi longtemps que vit `substanced.secret`.

Le gabarit moderne (`etc/production-modern.ini.example`) porte les
deux derniers ; le site refuse de démarrer sur une valeur qu'il ne
sait pas lire. Poser le premier vide les sessions en cours (un
témoin écrit de l'autre façon n'est pas lu) : un formulaire déjà
ouvert est à recharger, et les comptes liés au SSO y repassent —
sans s'en apercevoir tant que dure leur session Keycloak. Poser le
second ferme les témoins d'authentification plus anciens que cette
durée. Pour déconnecter **tout le monde** d'un coup — à l'ouverture
du site, ou après l'exposition d'un secret — changer
`substanced.secret` (qui est un navigateur) et `novaideo.secret`
(sa session, et les références de ses formulaires).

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

Une chose est demandée à AlirPunkto lui-même : confirmer la nouvelle
adresse d'un membre par un message envoyé **à cette adresse**, et
non à celle d'avant. D'ici là, KuneAgi fait confirmer de nouveau
l'adresse ici (*L'adresse d'un compte*), ce qui protège le compte
KuneAgi et non l'identité en amont (*Limites actuelles*).

## Ce que fait une connexion

1. **Aller-retour** : `state` anti-CSRF, `nonce` anti-rejeu et
   vérificateur PKCE à usage unique, valables dix minutes. Chaque
   onglet a le sien (trois à la fois au plus) ; un lien fabriqué par
   un tiers n'en défait aucun.
2. **Validation** : revendications du jeton d'identité (`iss`,
   `aud`, `exp`, `nonce`), sujet recoupé avec le point UserInfo. Les
   adresses du fournisseur viennent de son document de découverte,
   qui doit être celui de l'émetteur et désigner des points `https`.
3. **Statut d'abord** : dès que les groupes sont connus, un droit
   que Keycloak n'atteste plus (lire, contribuer) est retiré du
   compte déjà lié — avant tout autre contrôle, de sorte qu'une
   connexion interrompue plus loin (adresse absente, compte
   désactivé) ne laisse pas l'ancien droit en place.
   **Porte** ensuite : sans l'appartenance requise, refus, et la
   session de ce navigateur est fermée.
4. **Identité** : le compte est retrouvé par le **sujet OpenID
   Connect** (`sub`), mémorisé sur la Personne. Un changement
   d'adresse dans AlirPunkto n'est pas appliqué sur la parole de
   Keycloak : le compte garde son adresse, la nouvelle attend, et
   elle devient l'adresse du compte quand le membre la confirme ici
   (*L'adresse d'un compte*). Un sujet rencontré pour la
   première fois, dont l'adresse est celle d'un **compte
   préexistant**, ne reçoit pas ce compte : la connexion est
   refusée, le membre est invité à le lier (section suivante), et
   aucun second compte n'est créé. La correspondance porte sur le
   **champ courriel** des comptes, casse ignorée : un pseudonyme qui
   aurait la forme de l'adresse ne compte pas. Si deux comptes
   portent l'adresse, ou si le compte est déjà lié à une autre
   identité, la connexion est refusée aussi. Un compte déjà lié est
   reconnu même si la réponse ne porte pas d'adresse ; une première
   venue sans adresse est refusée. Sinon le compte est créé
   exactement comme le ferait `ConfirmRegistration` : sous
   `principals['users']`, nommage pseudonyme-d'abord, rôles `Member`
   et `Owner` de lui-même, état `active`, mot de passe local
   aléatoire — dans une langue que le site parle (la revendication
   `locale`, sinon celle du navigateur, sinon celle du site).
5. **Statut** : le droit de contribuer constaté est inscrit sur le
   compte, avec la date de la preuve. Il vaut dès cet instant pour
   toutes les sessions du compte, dans les deux sens.
6. **Connexion** : comme le formulaire, avec retour à la page
   demandée — jamais hors du site. La session du navigateur est
   marquée comme ouverte par le SSO pour ce compte (voir *Une seule
   porte pour les comptes liés*).

Les membres désactivés par un administrateur le restent : le SSO
respecte la même porte que le formulaire (état `active` ou
`SiteAdmin`).

## Un membre qui avait déjà un compte

Un membre historique a un compte KuneAgi, avec un mot de passe. Sa
première connexion par le SSO est refusée, avec un message qui dit
quoi faire :

1. se connecter **une fois avec le mot de passe** du compte (le
   formulaire de connexion peut en envoyer un nouveau par courriel) ;
2. choisir **« Lier mon compte »** dans le bandeau affiché après
   cette connexion, dans les dix minutes ;
3. s'authentifier chez Keycloak, qui le redemande même si une
   session y est ouverte.

De retour sur KuneAgi, le compte est le sien sous le SSO : mêmes
contributions, mêmes rôles, et le statut que Keycloak donne à
l'identité. Ce que le lien change sur le compte :

- son **mot de passe est remplacé** par un mot de passe aléatoire et
  son **jeton d'API est révoqué** (un administrateur du site garde
  son mot de passe, comme tout compte là où `local_login = true` :
  voir *Une seule porte pour les comptes liés*) ; les liens pour
  choisir un mot de passe qui lui avaient été envoyés et n'ont pas
  servi sont retirés ;
- son adresse reste celle qu'il avait : celle du fournisseur, si
  elle diffère, est proposée à son titulaire (*L'adresse d'un
  compte*) ;
- il ne se connecte plus, dès lors, que par le SSO.

Ce qui est contrôlé : le membre détient le compte (son mot de passe,
donné dans cette session du navigateur moins de dix minutes plus
tôt) et détient l'identité (une authentification chez Keycloak
postérieure à la demande, `auth_time`, comme pour un jeton d'API).
Le lien est refusé — et rien n'est modifié — si l'identité a déjà un
compte ici (deux comptes ne sont pas fusionnés), si le navigateur
n'est plus connecté au compte qui a fait la demande, ou si Keycloak
s'est contenté de se souvenir d'une session. Un lien qui ne peut pas
être honoré ne se rabat jamais sur une connexion ordinaire, qui
créerait un second compte.

**Pourquoi pas sur la foi de l'adresse.** Remettre un compte à qui
présente son adresse, c'est croire le fournisseur sur cette adresse
— et, à travers lui, toute application qui peut l'y écrire.
`oidc_sso.adopt_by_email = true` rétablit ce comportement :
l'adresse doit être vérifiée et portée par un seul compte, et ce
compte ne doit pas détenir plus que les droits d'un membre
(administrateurs, modérateurs, examinateurs lient toujours) ; le
compte repris perd son mot de passe et son jeton comme ci-dessus. Ne
l'activer que là où toute adresse du fournisseur est vérifiée par un
message envoyé **à cette adresse**, ce qu'AlirPunkto ne fait pas
aujourd'hui pour un changement d'adresse. Un avertissement le
rappelle à chaque démarrage.

**Si les identités sont renumérotées** chez le fournisseur (realm
reconstruit, annuaire fédéré de nouveau), les sujets changent et les
comptes liés ne sont plus reconnus : le membre est refusé, son
adresse étant déjà liée à une autre identité. Un administrateur du
site détache le compte, depuis `pshell` :

    >>> request.root = root
    >>> from novaideo import oidc_sso
    >>> person = oidc_sso.find_person_by_email('membre@example.org')
    >>> oidc_sso.unbind_subject(root, person)
    >>> import transaction; transaction.commit()

Le compte redevient un compte local, sans mot de passe ni jeton :
son titulaire demande un mot de passe par courriel, se connecte et
le lie.

Détacher retire le compte à l'identité qu'il avait — et à qui tenait
cette identité. Cela **ferme donc aussi toutes les sessions de
navigateur du compte** : le témoin d'authentification d'un
navigateur connecté jusqu'au détachement ne désigne plus personne,
sur aucune page, pour de bon, que le connecteur soit encore
configuré ou non. (Le témoin porte l'instant où son navigateur s'est
connecté, qu'un renouvellement du témoin ne change pas ; un témoin
écrit avant que les témoins ne le portent est fermé avec les
autres.) Une session ouverte ensuite est marquée pour la liaison
sous laquelle elle a été ouverte : lié à une autre identité, le
compte ne prend pas une session de son ancienne liaison pour une
session de la nouvelle. Les liens pour choisir un mot de passe
envoyés et non utilisés sont retirés, de même qu'une adresse qui
attendait sa confirmation. Avant de détacher, vérifier que l'adresse
du compte est bien celle de son titulaire : c'est là que part le
nouveau lien de mot de passe.

## L'adresse d'un compte

L'adresse d'un compte reçoit ses messages et, là où le compte a une
porte par mot de passe (un administrateur du site, `local_login`,
un compte détaché plus tard), les liens qui permettent de le
récupérer. Que Keycloak se porte garant d'une adresse n'en fait pas
une adresse que son membre lit : AlirPunkto confirme un changement
par un message à l'adresse **d'avant**. Un changement est donc
**proposé** par le fournisseur et **appliqué** par le membre :

1. Keycloak donne une autre adresse que celle du compte, s'en porte
   garant (`email_verified`, sauf `require_verified_email = false`)
   et aucun autre compte ne la porte ici. Le compte **garde son
   adresse** ; la nouvelle attend, et un message lui est envoyé. Ce
   message ne nomme ni le compte ni son titulaire — qui lit cette
   boîte est peut-être quelqu'un d'autre.
2. Le membre, **connecté ici**, ouvre le lien du message. La page
   (`@@confirmaddress`) montre les deux adresses et pose la
   question.
3. Il confirme, par le formulaire de cette page : la nouvelle
   adresse est celle du compte, et les liens pour choisir un mot de
   passe envoyés à la boîte d'avant sont retirés.

Lire la boîte ne suffit pas (le lien ouvert sans être connecté mène
à la page de connexion ; ouvert par un autre compte, il ne fait
rien), être connecté ne suffit pas non plus, et suivre un lien ne
change rien par lui-même : le changement est l'envoi d'un formulaire
de cette session.

- Un lien sert **une fois**, pendant **deux jours**. La page renvoie
  un message sur demande : à dix minutes d'intervalle, **cinq
  messages au plus** pour une adresse, chacun remplaçant le lien du
  précédent. Le premier message part de lui-même, les suivants
  seulement sur demande : on n'écrit pas indéfiniment à une boîte
  qui n'est pas celle du membre.
- À chaque connexion, un avis rappelle au membre qu'une adresse
  attend, avec le lien vers cette page.
- Plus rien n'attend dès que Keycloak redonne l'adresse du compte,
  une adresse dont il ne se porte pas garant, ou une adresse qu'un
  autre compte porte. Si un autre compte a pris l'adresse
  entre-temps, la confirmation est refusée.
- Le **formulaire de profil** d'un compte lié n'a pas de champ
  d'adresse : son adresse se change à la coopérative, puis se
  confirme ici. (Un compte local change toujours son adresse dans
  son profil, comme il l'a toujours fait.)
- L'adresse d'un **nouveau** compte est celle que Keycloak donne à
  sa première visite : voir *Limites actuelles*.

## Une seule porte pour les comptes liés

Un compte lié au SSO ne passe plus par un mot de passe, ni sur le
formulaire web ni sur la connexion JSON de l'API (`@@json_login`) :
sans cela, une réinitialisation de mot de passe par courriel
contournerait Keycloak. Le formulaire le refuse en désignant le
bouton, et aucun message de réinitialisation n'est envoyé pour lui.
Les administrateurs du site (`SiteAdmin`) gardent le formulaire —
aucun verrouillage si Keycloak tombe.
`oidc_sso.local_login = true` rouvre le mot de passe à tous.

La règle est tenue sur la session elle-même, quoi qui l'ait
ouverte : une session de navigateur d'un compte lié qui n'a pas été
ouverte par le SSO (ou par le jeton d'API du compte) — le formulaire
de connexion de l'interface d'administration, un connecteur de
réseau social, un mot de passe d'avant le lien — est renvoyée par le
SSO à son premier chargement de page, et refusée pour tout le reste.
De même, les connecteurs de réseaux sociaux ne créent plus de compte
quand `required_values` tient la porte, et n'ouvrent pas un compte
lié.

La marque que porte une session désigne la liaison sous laquelle
elle a été ouverte : un compte détaché puis relié — à la même
identité ou à une autre — ne prend pas une session de son ancienne
liaison pour une session ouverte par le SSO (*Un membre qui avait
déjà un compte*).

Une session restée inactive plus longtemps que la durée de session
du site (sept heures) repasse par le SSO de la même façon, sans rien
voir tant que la session Keycloak dure.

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
renvoi. Le délai s'applique dès que l'un des deux niveaux est
restreint — avec une porte et pas de second niveau aussi : un membre
parti ne continue pas d'écrire par envois de formulaire.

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

Un jeton, c'est le compte : la page ne le montre qu'**à son
titulaire**. Un administrateur du site qui ouvre la page d'un membre
y lit qu'un jeton existe, pas le jeton. Lier ou reprendre un compte
révoque le jeton qu'il avait.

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
exclusion, publication, amendements, corrections) ne retient que ses
membres Coopérateurs, et le vote lui-même est refusé à qui ne l'est
pas ou plus, administrateur du site compris. Une demande d'admission
à un groupe dont aucun membre ne peut voter est acceptée, comme pour
un groupe vide ; celle dont le scrutin ne peut pas démarrer n'est
pas conservée, et le membre la redépose. L'auteur qui publie sa
proposition garde ce droit sans
être Coopérateur (un administrateur du site, par exemple), mais ses
deux votes initiaux — durée du cycle, publication — ne sont inscrits
dans les urnes que s'il peut voter. Il en va de même de la notation
des membres d'un groupe de travail. Une proposition soumise à
modération avant cette version, et décidée après, est publiée sans
ces deux votes : le droit de l'auteur au jour de la soumission n'a
pas été noté.

**Un bulletin nomme les candidats de son scrutin.** Quand le
formulaire qui juge les amendements d'une proposition est refusé
(une ligne laissée vide), il est réaffiché à partir de ce que le
navigateur a envoyé — et il décrivait l'objet, quel qu'il soit, que
le navigateur y avait nommé : le texte d'un amendement d'un autre
groupe de travail, par exemple. Les candidats sont désormais ceux du
scrutin conservé côté serveur. Un bulletin qui nomme autre chose,
nomme deux fois un candidat, ou porte un jugement que le scrutin ne
propose pas est refusé et n'en montre rien ; le vote et le
dépouillement ignorent ce qui n'est pas un de leurs candidats.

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

**Un scrutin démarre en une transaction ou pas du tout.** Ce que
le moteur écrit en cours de route est retenu jusqu'à ce que le
scrutin soit complet : il n'y a donc jamais de scrutin à moitié
construit à retrouver, à finir ou à nettoyer. Si le démarrage échoue
— même avec des électeurs disponibles — ou si le serveur s'arrête
au milieu, il n'en reste rien et le dossier attend simplement encore
(`moderation: the ballot … could not start`). Un dossier n'est
inscrit dans la file que lorsqu'il doit attendre, dans la
transaction qui le laisse en attente ; il en sort dans la
transaction qui démarre son scrutin, ou lorsqu'il n'attend plus
(décidé par un modérateur, supprimé). Rien ne retire jamais un
scrutin : un vote déjà déposé n'est pas perdu par une reprise.

La notification poussée qui prévient un électeur de son scrutin part
**une fois la transaction validée**, comme les courriels : quand
deux connexions reprennent le même dossier en même temps, la requête
rejouée ne prévient personne deux fois, et seul l'électeur du
scrutin finalement retenu est prévenu.

**Ce qu'une version antérieure a laissé.** Une base qui a tourné
sous une version où un démarrage pouvait être interrompu — toute
version d'avant ce connecteur, et ses premiers états — peut porter
un processus de scrutin **sans urne** : personne ne peut y voter. Il
n'est plus pris pour le scrutin de son dossier. Le dossier continue
d'attendre, et la coquille est retirée dans la transaction qui
démarre son scrutin ; une candidature à un groupe de travail bloquée
derrière une telle coquille peut être redéposée, et ne se compte
plus elle-même dans son plafond. N'est retiré que ce qui ne porte ni
vote, ni votant, ni processus où voter ; une erreur de lecture est
une erreur, jamais une raison de retirer.

Un dossier qu'une telle coquille avait **sorti de la file** y est
remis par un administrateur, une fois, après la mise à jour
(`pshell`) :

    >>> request.root = root
    >>> from novaideo import moderation_hold
    >>> [(kind, list(content.state))
    ...  for kind, content in moderation_hold.stranded(root)]
    >>> moderation_hold.requeue_stranded(root)
    >>> import transaction; transaction.commit()

`stranded` liste les dossiers dans leur état d'attente, d'un genre
soumis à modération, sans scrutin où quelqu'un puisse voter, et dans
aucune file ; `requeue_stranded` les y inscrit et renvoie leur
nombre — leur scrutin démarre à la connexion du prochain Coopérateur
qui peut voter. Les deux ne répondent rien tant que le connecteur
n'est pas configuré (un dossier sans électeur y est décidé par
défaut). Aucune étape de l'évolution de la base ne le fait : la
procédure de migration tient pour un signal d'arrêt toute évolution
qui n'est pas vide.

Deux requêtes qui traitent le même dossier en même temps — deux
connexions qui le reprennent, une connexion et un modérateur qui le
décide, une soumission rejouée après un conflit — écrivent les mêmes
objets : le stockage refuse la seconde, qui est rejouée et voit ce
que la première a fait. Une soumission n'est pas dupliquée, un
dossier ne reçoit pas deux urnes.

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
dit au démarrage). Pour la même raison, le document de découverte
doit être celui de l'émetteur (l'`issuer` qu'il annonce est celui
qui est configuré) et ses trois points des adresses `https` : sinon
la connexion est refusée et le document n'est pas conservé. Garder
le secret client hors du dépôt.

**Formulaires.** La bibliothèque de formulaires croyait le champ
caché qui désigne l'objet qu'un formulaire modifie
(`__objectoid__`) : quiconque pouvait envoyer un formulaire — celui
d'inscription est ouvert à tous — pouvait en faire écrire les
valeurs sur n'importe quel objet du site, l'adresse et le mot de
passe d'un autre membre compris. KuneAgi scelle cette référence
(`novaideo/form_guard.py`) : elle est signée pour le membre, pour le
formulaire (sa vue, et l'objet sur lequel porte cette vue) et pour
le champ, et un formulaire qui revient avec toute autre référence
est refusé (« Ce formulaire n'est plus valide »), avant que rien ne
soit lu ni écrit. Le vrai correctif relève du fork `pontus`, où
l'objet modifié devrait être choisi par le serveur.

**Actions.** Le droit de contribuer est contrôlé là où les actions
sont validées et, une seconde fois, là où elles sont exécutées : une
vue qui ne valide pas n'exécute plus une action pour un lecteur.

**Témoins.** Voir *Côté KuneAgi*. Sauf
`novaideo.session_serializer = json`, le témoin de session est un
pickle (Pyramid 1.x) : il est alors exactement aussi sûr que
`novaideo.secret` est secret — qui l'apprend exécute du code sur le
serveur (audit de décembre 2026, §4, S1). Le témoin
d'authentification vit ce que dit `novaideo.auth_timeout`, sans fin
par défaut.

## Limites actuelles

- La déconnexion reste locale : quitter KuneAgi ne ferme pas la
  session Keycloak.
- Deux niveaux seulement : les rôles Keycloak ne sont pas traduits
  en rôles KuneAgi (modérateur, examinateur…), qui restent attribués
  par un administrateur du site. Un modérateur doit être Coopérateur
  pour exercer.
- Un lecteur ne modifie pas son profil KuneAgi et ne tient pas de
  favoris : lecture stricte. Un lecteur écrit encore quelques
  marques qui ne concernent que son propre compte : alertes et
  commentaires lus, avancement de la visite guidée, abonnement de
  son navigateur aux notifications.
- La preuve est celle du compte, pas de la session : une session de
  navigateur repasse par Keycloak quand la preuve de son compte
  expire, ou après sept heures d'inactivité — pas à intervalles qui
  lui seraient propres.
- L'amorçage d'AlirPunkto range son compte administrateur dans les
  deux groupes : sur KuneAgi ce compte est un Coopérateur comme un
  autre, et ne reçoit aucun rôle KuneAgi.
- Détacher un compte dont l'identité a été renumérotée (voir *Un
  membre qui avait déjà un compte*) n'a pas d'écran : cela se fait
  depuis `pshell`, un compte à la fois.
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
  sont pas resynchronisés ensuite ; une nouvelle adresse est
  proposée à son titulaire et appliquée une fois confirmée
  (*L'adresse d'un compte*).
- L'adresse d'un **nouveau** compte est celle que Keycloak donne à
  sa première visite, et rien ne lui est envoyé à confirmer.
  AlirPunkto prouve une adresse à l'inscription d'un membre, pas
  quand il en change : un membre qui a changé la sienne là-bas avant
  de venir ici arrive avec une adresse que personne n'a prouvée. Et
  quoi que KuneAgi fasse d'une adresse, qui lit la boîte que porte
  l'annuaire peut y demander à AlirPunkto un nouveau mot de passe,
  et entrer par le SSO. Le correctif relève d'AlirPunkto : confirmer
  un changement par un message à la **nouvelle** adresse.
- Une urne vide qu'un démarrage interrompu a laissée sur un contenu
  sans la rattacher à son processus (l'autre sorte de reste) n'est
  pas retirée : elle se lit comme un scrutin où personne n'a voté.
  Pour une candidature à un groupe de travail, elle en empêche une
  nouvelle jusqu'à la fin de sa période de validité.
- Un compte local (jamais lié) change toujours son adresse dans son
  profil sans confirmation, comme il l'a toujours fait.
- Un changement de statut qu'aucune connexion ne vient constater
  n'est appliqué qu'à l'expiration de la preuve (`recheck_after`),
  et dépend de la fraîcheur de Keycloak.
