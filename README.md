# ArchiLAN Archipelago

[![Tests puis publication](https://github.com/ArchiLAN-dev/archilan-archipelago/actions/workflows/docker-publish.yml/badge.svg?branch=master)](https://github.com/ArchiLAN-dev/archilan-archipelago/actions/workflows/docker-publish.yml)

Image Docker d'[Archipelago](https://github.com/ArchipelagoMW/Archipelago) (version 0.6.8, téléchargée au build) et scripts Python qui l'entourent pour [archilan.fr](https://archilan.fr) : génération de multiworlds, introspection des apworlds, serveur de session, suivi de ce qui est atteignable.

## Place dans le système

L'orchestrateur Go (`archilan-orchestrateur`) lance des conteneurs de cette image : des conteneurs jetables, sans réseau, pour la génération et la lecture de fichiers, et un conteneur par session de jeu. L'API d'archilan.fr consomme leurs résultats (JSON sur la sortie standard, archive de partie) par l'intermédiaire de l'orchestrateur. Le bridge de la session interroge le suivi d'atteignabilité par un socket Unix du volume de session.

## Scripts principaux

| Script | Rôle |
|---|---|
| `generate_multiworld.py` | Génère le multiworld d'une session à partir des YAML des joueurs et des apworlds ; `--list_required_files` liste les fichiers (ROM...) qu'un jeu exige. |
| `introspect_options.py` | Lit un apworld et sort en JSON ses options (type, valeurs, défauts), ses emplacements et ses objets. |
| `generate_template.py` | Produit le gabarit YAML d'un jeu à partir de son apworld. |
| `read_multidata.py` | Lit la table des slots d'une seed générée ailleurs, avec le dépickleur restreint d'Archipelago. |
| `ap_server.sh` | Point d'entrée d'une session : rend le volume à un utilisateur non privilégié, lance `reachable_host.py` puis `ArchipelagoServer`. |
| `reachable.py`, `reachable_host.py` | Calcule les emplacements atteignables d'un slot avec la logique d'Archipelago ; l'hôte le sert au bridge sur le socket de la session. |

Les modules partagés (`apworld_import.py`, `generation_setup.py`, `option_schema.py`...) sont installés dans `site-packages` ; le Dockerfile vérifie au build qu'ils s'importent.

## Construire l'image

```sh
docker build -t archilan-archipelago .
```

La CI publie l'image sur `ghcr.io/archilan-dev/archipelago` à chaque push sur `master` et à chaque tag `v*.*.*`, après les tests.

## Lancer les tests

Les tests n'importent pas Archipelago (modules bouchonnés ou fonctions compilées depuis le source) : ils tournent hors de l'image, avec Python 3.13.

```sh
pip install -r requirements-test.txt
ruff check .
pytest
```

## Licence

Distribué sous la Licence publique de l'Union européenne (EUPL) v1.2, voir [`LICENSE`](LICENSE). © 2026 Jean Marius.

Le nom et le logo ArchiLAN ne sont pas couverts par cette licence. Archipelago, téléchargé au build de l'image, reste sous sa propre licence (MIT, © Archipelago contributors).
