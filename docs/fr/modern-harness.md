# Le harnais moderne (Python 3.12)

*Compagnon de la phase 3. English version: [`../en/modern-harness.md`](../en/modern-harness.md).*

Trois étages, tous versionnés :

1. **Les harnais de test** (`novaideo/testing.py` et le `testing.py` de
   chaque bibliothèque) sont bi-pile : ils empruntent d'abord le chemin
   historique, et ne se replient (mailer direct, stockage frais) que
   sur le conflit de configuration moderne. Le même arbre de travail
   sert les deux piles.
2. **Un seul verrou pour tous les épinglages** : `pyproject.toml`
   (PEP 621) déclare les dépendances et `uv.lock` les épingle toutes —
   versions PyPI *et* commits git du trio et des satellites. Un commit
   KuneAgi donné reconstruit toujours le même environnement ; le
   workflow `py312-tests` le construit exactement comme un
   déploiement (`SIBLINGS=0`).
3. **L'environnement de développement intégré** — ce document.
   `tools/bootstrap-modern.sh` lance `uv sync --locked` dans
   `.venv312` puis, pour le travail inter-dépôts, superpose les
   checkouts frères en *editable* aux commits verrouillés :

```bash
git clone git@github.com:michaellaunay/dace.git
git clone git@github.com:michaellaunay/pontus.git
git clone git@github.com:michaellaunay/daceui.git
git clone git@github.com:michaellaunay/KuneAgi.git
cd KuneAgi
tools/bootstrap-modern.sh
.venv312/bin/python -m zope.testrunner --test-path=. -s novaideo
```

Frères présents → superposition editable ; absents (ou `SIBLINGS=0`)
→ les commits verrouillés dans `uv.lock`. Le script se clôt sur
`tools/patch_graphql1_py312.py` (le schéma GraphQL est d'ère
graphene 1 ; l'outil porte la pile d'époque installée — idempotent).
`uv` est pris dans le `PATH` ; à défaut le script en installe une
copie privée dans `.uv/`.

Le jumeau legacy est inchangé : `./run.sh test -s novaideo` lance le
conteneur certifié de 2017 (il lit toujours `setup.py`, conservé comme
simple relais legacy). Les deux doivent rester verts.

## Discipline des dépendances (pyproject + uv, 05/12/2026)

- **`uv.lock` est l'unique source d'épinglage.** Il remplace
  `constraints-modern.txt` et `tox.ini` ; rien ne s'installe en dehors
  (`uv sync --locked` échoue si le verrou est en retard sur
  `pyproject.toml`).
- **Bouger un épinglage est un acte délibéré** : `uv lock --upgrade`
  (tout ce qui est permis), ou `uv lock --upgrade-package
  ecreall-dace` pour avancer une seule tête git. Rejouer la suite,
  committer `uv.lock`.
- **Retenus volontairement** (voir les commentaires de
  `pyproject.toml`) : `pyramid<2` (substanced), le quatuor graphene 1
  (`graphene==1.4.2 graphql-core==1.1 graphql-relay==0.4.5
  promise<2.1`, porté en place — promise compris) et `setuptools<81`
  (tiré par deform 3 ; pyramid 1.10 a besoin de `pkg_resources` à
  l'exécution).
- **Les sources git sont des références directes** dans
  `pyproject.toml` (`ecreall_dace @ git+https://…`) : les `ecreall_*`
  de 2017 sur PyPI et le `graphql-wsgi` retiré ne peuvent plus être
  pris par accident.
- `[tool.uv] link-mode = "copy"` : le portage graphene réécrit des
  fichiers installés, qui ne doivent pas être des liens vers le cache
  partagé de uv.
- Les paquets à porter se localisent via `sysconfig` **sans les
  importer** (l'import crashe avant portage : paradoxe d'amorçage).
- Côté legacy, `setup.py` garde les métadonnées de 2017 (dont
  `graphql-wsgi`, par lequel le buildout trouve son egg d'époque dans
  le cache) et s'en remet à `pyproject.toml` dès Python ≥ 3.7.

## Écrire des tests de niveau behavior (idiomes de campagne)

La campagne de caractérisation de juillet 2026 a fixé ces idiomes — à
réutiliser pour épingler de nouvelles familles de processus :

- **Piloter les actions par node id** via `getAllBusinessAction`, et
  FILTRER par `process_id` quand le nom de nœud est commun (`creat`
  existe sur plusieurs familles au root).
- **Les actions créatrices de contenu** prennent
  `{'_object_data': <instance de contenu>}` ; les clés requises
  affleurent en `KeyError` — les épingler (`explanation`, `roles`, le
  mapping imbriqué `change_password`, `password`).
- **Épingler les ensembles d'actions exactement** (égalité d'ensembles
  de `process_id + '.' + node_id`) par rôle et par état — les gardes
  SONT le modèle de sécurité. Se souvenir de l'override SiteAdmin de
  niveau dace : l'admin voit toutes les actions, donc les pins
  négatifs exigent un membre simple ou l'anonyme.
- **Les auteurs doivent être de vraies Persons** : les flux d'alerte
  lisent `user_locale`, absent de l'admin substanced brut.
- **L'abonné d'audit de substanced** (LoggedIn) lit
  `request.context` — le poser (le root) sur la requête de test.
- **Importer un module de behaviors** depuis un test exige l'amorçage
  du cycle historique : `import novaideo.views` d'abord.
- **Couverture** : mesurer avec `--source=novaideo` (forme module) sur
  le seul module de tests — viser un sous-paquet de processus casse la
  collecte ; lancer la suite complète nue, dans sa propre invocation.

### Conduire un scrutin dans un test

Le nœud de décision d'un scrutin de modération se termine à
l'ÉCHÉANCE en production (le sous-processus de vote est fermé par
minuterie). Après le dernier bulletin, invoquer directement
l'achèvement du nœud — le chemin de code exact que l'échéance
exécute :

    action = sujet.ballot_processes[0].get_actions('start_ballot')[0]
    action.after_execution(sujet, request)

Lire les électeurs RÉELS dans le report du scrutin (le tirage est
aléatoire et tout membre est dans l'urne — y compris les fraîchement
créés).

### Lancer la suite (deux moitiés)

La passe unique a dépassé une invocation ; certifier en deux passes
dont les comptes doivent s'additionner :

    zope.testrunner ... -m '!novaideo.tests.test_(question_lifecycle|user_lifecycle|invitation_lifecycle|registration_lifecycle|reports_lifecycle|ballot_conduct|moderate_registration)'
    zope.testrunner ... -m 'novaideo.tests.test_(question_lifecycle|user_lifecycle|invitation_lifecycle|registration_lifecycle|reports_lifecycle|ballot_conduct|moderate_registration)'
