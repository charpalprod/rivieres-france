#!/usr/bin/env python3
"""
Collecte les mesures de Hub'Eau (API Hydrométrie) pour toute la France et les range
en petits fichiers JSON, un par département, que la page web lit instantanément.

Pour chaque station :
  - la dernière mesure temps réel (débit Q, sinon hauteur H) ;
  - la semaine : 1 mesure toutes les 12 h (issue des mesures temps réel) ;
  - le mois : 1 valeur par jour (débit moyen journalier QmnJ, sinon hauteur maximale journalière HIXnJ).

Utilisation :
  python3 scripts/collecter.py [dossier_de_sortie] [--deps 48,30]
Bibliothèque standard uniquement, aucune installation.
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("HUBEAU_API", "https://hubeau.eaufrance.fr/api/v2/hydrometrie").rstrip("/")
GEOJSON_URL = os.environ.get(
    "GEOJSON_URL",
    "https://raw.githubusercontent.com/gregoiredavid/france-geojson/master/departements-version-simplifiee.geojson",
)
THREADS = int(os.environ.get("THREADS", "12"))
BUDGET_MIN = float(os.environ.get("BUDGET_MIN", "50"))
PAQUET_ELAB = 50
SEUIL_MINI = 0.20
UA = "rivieres-france/1.2 (projet personnel, GitHub Actions)"

verrou = threading.Lock()
stats = {"requetes": 0, "echecs_reseau": 0}


def get_json(url_str, essais=4, delai=1.5):
    """GET avec nouveaux essais (5xx, délais dépassés, 429). Une erreur 4xx est définitive."""
    derniere = None
    for i in range(essais):
        with verrou:
            stats["requetes"] += 1
        try:
            req = urllib.request.Request(
                url_str,
                headers={"User-Agent": UA, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=45) as r:
                corps = r.read()
            return json.loads(corps) if corps.strip() else {"data": []}
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise
            derniere = e
        except Exception as e:
            derniere = e
        with verrou:
            stats["echecs_reseau"] += 1
        time.sleep(delai * (2 ** i))
    raise derniere


def url(chemin, **params):
    return f"{API}/{chemin}?" + urllib.parse.urlencode(params, safe=",:")


def get_all_pages(premiere_url, max_pages=50):
    """Récupère toutes les pages via `next` tant qu'une page suivante existe."""
    courante = premiere_url
    lignes_totales = []
    for _ in range(max_pages):
        d = get_json(courante)
        data = d.get("data") or []
        lignes_totales.extend(data)
        suivant = d.get("next")
        if suivant and suivant != courante:
            courante = suivant
        else:
            break
    return lignes_totales


def horodatage(texte):
    """'2026-12-01T10:05:00Z' ou '2026-12-01' -> secondes depuis 1970 (UTC)."""
    d = datetime.fromisoformat(texte.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def paquets(liste, n):
    for i in range(0, len(liste), n):
        yield liste[i : i + n]


def espacer(points, pas_s):
    """Garde un point tous les pas_s secondes (au moins) et toujours le dernier."""
    sortie, dernier = [], None
    for t, v in points:
        if dernier is None or t - dernier >= pas_s - 60:
            sortie.append([t, v])
            dernier = t
    if points and sortie[-1][0] != points[-1][0]:
        sortie.append(list(points[-1]))
    return sortie


def normaliser_dep(val):
    if val is None:
        return "?"
    s = str(val).strip().upper()
    if s.isdigit() and len(s) == 1:
        s = "0" + s
    return s if s else "?"


# ---- Stations ---------------------------------------------------------------
def lister_stations(deps_voulus=None):
    """Toutes les stations en service, avec pagination suivie."""
    champs = (
        "code_station,libelle_station,libelle_cours_eau,"
        "latitude_station,longitude_station,code_departement"
    )
    vues, stations = set(), []

    if deps_voulus:
        for dep in sorted(deps_voulus):
            u = url(
                "referentiel/stations",
                en_service=1,
                code_departement=dep,
                size=1000,
                fields=champs,
            )
            recues = get_all_pages(u, max_pages=20)
            print(f"  API Hub'Eau pour dep={dep} : {len(recues)} stations brutes")
            for x in recues:
                code = x.get("code_station")
                if code and code not in vues:
                    vues.add(code)
                    stations.append(x)
    else:
        u = url("referentiel/stations", en_service=1, size=2000, fields=champs)
        for x in get_all_pages(u, max_pages=50):
            code = x.get("code_station")
            if code and code not in vues:
                vues.add(code)
                stations.append(x)

    return [
        s
        for s in stations
        if s.get("latitude_station") is not None and s.get("longitude_station") is not None
    ]


# ---- Semaine : mesures temps réel allégées ----------------------------------
def _points(lignes):
    return sorted(
        (horodatage(l["date_obs"]), l["resultat_obs"])
        for l in lignes
        if l.get("resultat_obs") is not None and l.get("date_obs")
    )
