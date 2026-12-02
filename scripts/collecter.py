#!/usr/bin/env python3
"""
Collecte les mesures de Hub'Eau (API Hydrométrie) pour toute la France et les range
en petits fichiers JSON, un par département, que la page web lit instantanément.

Pour chaque station :
  - la dernière mesure temps réel (débit Q, sinon hauteur H) ;
  - la semaine : 1 mesure toutes les 12 h (issue des mesures temps réel, pas horaire) ;
  - le mois : 1 valeur par jour (débit moyen journalier QmnJ, sinon hauteur maximale journalière HIXnJ).

Règles de l'API respectées (d'après son Swagger officiel) :
  - « timestep » (10 à 60 min) ne marche que pour UNE station à la fois ;
  - « code_entite » accepte au plus 100 codes ; les URL font moins de 2 083 caractères.
Le mois est récupéré en premier (peu de requêtes) : même si le temps manque pour la semaine, tout est publié.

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
    "https://raw.githubusercontent.com/gregoiredavid/france-geojson/master/departements-version-simplifiee.geojson")
THREADS = int(os.environ.get("THREADS", "8"))
BUDGET_MIN = float(os.environ.get("BUDGET_MIN", "50"))   # au-delà, les stations restantes sont laissées de côté
PAQUET_ELAB = 60                      # stations par requête pour les moyennes journalières
SEUIL_MINI = 0.20                     # publication annulée seulement si moins de 20 % des stations ont des données
UA = "rivieres-france/1.0 (projet personnel, GitHub Actions)"

verrou = threading.Lock()
stats = {"requetes": 0, "echecs_reseau": 0}


def get_json(url, essais=4, delai=1.5):
    """GET avec nouveaux essais (5xx, délais dépassés, 429). Une erreur 4xx est définitive."""
    derniere = None
    for i in range(essais):
        with verrou:
            stats["requetes"] += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=45) as r:
                corps = r.read()
            return json.loads(corps) if corps.strip() else {"data": []}
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise
            derniere = e
        except Exception as e:                      # réseau, délai, JSON tronqué…
            derniere = e
        with verrou:
            stats["echecs_reseau"] += 1
        time.sleep(delai * (2 ** i))
    raise derniere


def url(chemin, **params):
    return f"{API}/{chemin}?" + urllib.parse.urlencode(params, safe=",:")


def horodatage(texte):
    """'2026-12-01T10:05:00Z' ou '2026-12-01' -> secondes depuis 1970 (UTC)."""
    d = datetime.fromisoformat(texte.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def paquets(liste, n):
    for i in range(0, len(liste), n):
        yield liste[i:i + n]


def espacer(points, pas_s):
    """Garde un point tous les pas_s secondes (au moins) et toujours le dernier."""
    sortie, dernier = [], None
    for t, v in points:
        if dernier is None or t - dernier >= pas_s - 60:
            sortie.append([t, v]); dernier = t
    if points and sortie[-1][0] != points[-1][0]:
        sortie.append(list(points[-1]))
    return sortie


# ---- Stations ---------------------------------------------------------------
def lister_stations():
    """Toutes les stations en service. On lit les pages jusqu'à ce qu'il n'y ait plus rien de nouveau,
    sans se fier à la taille de page ni au lien « next » (l'API peut plafonner la taille)."""
    champs = "code_station,libelle_station,libelle_cours_eau,latitude_station,longitude_station,code_departement"
    vues, stations = set(), []
    for page in range(1, 400):
        d = get_json(url("referentiel/stations", en_service=1, size=5000, page=page, fields=champs))
        data = d.get("data") or []
        nouvelles = [x for x in data if x.get("code_station") not in vues]
        if not nouvelles:
            break
        for x in nouvelles:
            vues.add(x["code_station"])
        stations += nouvelles
        if page == 1:
            print(f"  page 1 : {len(data)} stations reçues (taille de page effective)")
    return [s for s in stations if s.get("latitude_station") and s.get("longitude_station")]


# ---- Semaine : mesures temps réel, une station à la fois ----------------------
def _lignes(code, grandeur, **extra):
    d = get_json(url("observations_tr", code_entite=code, grandeur_hydro=grandeur, sort="desc",
                     fields="code_station,date_obs,resultat_obs", **extra))
    return d.get("data") or []


def _points(lignes):
    return sorted((horodatage(l["date_obs"]), l["resultat_obs"]) for l in lignes if l.get("resultat_obs") is not None)


def lire_temps_reel(code):
    """-> (grandeur, points croissants) ou (None, []). Hub'Eau garde un mois d'historique.
    Cas courant : 1 seule requête (débit à pas horaire). Une station sans débit coûte 2 requêtes."""
    for g in ("Q", "H"):
        lignes = _lignes(code, g, timestep=60, size=180)           # 1 mesure par heure, 7,5 jours
        if lignes:
            return g, _points(lignes)
    # Rien au pas horaire : horodatages irréguliers, ou aucune mesure du tout ?
    d = get_json(url("observations_tr", code_entite=code, grandeur_hydro="Q,H", sort="desc", size=1,
                     fields="code_station,grandeur_hydro,date_obs,resultat_obs"))
    premier = (d.get("data") or [None])[0]
    if not premier:
        return None, []
    g = premier.get("grandeur_hydro") or "Q"
    return g, _points(_lignes(code, g, size=2100))


def semaine(code):
    """-> (grandeur, dernier [t,v], série 12 h) ou None si aucune mesure."""
    g, pts = lire_temps_reel(code)
    if not pts:
        return None
    limite = pts[-1][0] - 7 * 86400
    return g, [pts[-1][0], pts[-1][1]], espacer([p for p in pts if p[0] >= limite], 12 * 3600)


# ---- Mois : moyennes journalières (obs_elab), 60 stations par requête -------------
def moyennes_journalieres(codes, grandeur_elab, depuis):
    resultat = {}

    def paquet(chunk):
        d = get_json(url("obs_elab", code_entite=",".join(chunk), grandeur_hydro_elab=grandeur_elab,
                         date_debut_obs_elab=depuis, size=20000,
                         fields="code_station,date_obs_elab,resultat_obs_elab"))
        return d.get("data") or []

    with ThreadPoolExecutor(THREADS) as ex:
        for lignes in ex.map(lambda c: _essayer(paquet, c), list(paquets(codes, PAQUET_ELAB))):
            for l in lignes:
                if l.get("resultat_obs_elab") is not None:
                    resultat.setdefault(l["code_station"], []).append((horodatage(l["date_obs_elab"]), l["resultat_obs_elab"]))
    return {c: sorted(p) for c, p in resultat.items()}


def _essayer(fonction, argument):
    try:
        return fonction(argument)
    except Exception as e:
        print(f"  ! échec d'un paquet : {e}", file=sys.stderr)
        return []


def arrondi(v):
    return round(v, 2) if isinstance(v, float) else v


# ---- Programme --------------------------------------------------------------
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sortie = Path(args[0] if args else "site")
    deps_voulus = None
    if "--deps" in sys.argv:
        deps_voulus = set(sys.argv[sys.argv.index("--deps") + 1].split(","))
    debut = time.time()

    (sortie / "data" / "dep").mkdir(parents=True, exist_ok=True)
    print("Liste des stations…")
    stations = lister_stations()
    if deps_voulus:
        print(f"  (test limité aux départements {', '.join(sorted(deps_voulus))})")
        stations = [s for s in stations if str(s.get("code_departement")) in deps_voulus]
    par_code = {}
    for st in stations:
        k = str(st.get("code_departement") or "?")
        par_code[k] = par_code.get(k, 0) + 1
    print(f"  {len(stations)} stations en service dans {len(par_code)} départements")
    print("  plus gros départements : " + ", ".join(f"{k}={v}" for k, v in sorted(par_code.items(), key=lambda kv: -kv[1])[:8]))
    if not stations:
        sys.exit("Aucune station reçue : abandon.")
    codes = [s["code_station"] for s in stations]

    print("Moyennes journalières du mois (une requête pour 60 stations)…")
    depuis = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%d")
    q = moyennes_journalieres(codes, "QmnJ", depuis)
    manquantes = [c for c in codes if c not in q]
    h = moyennes_journalieres(manquantes, "HIXnJ", depuis) if manquantes else {}
    print(f"  {len(q)} stations avec débit moyen, {len(h)} avec hauteur maximale ({round(time.time() - debut)} s)")

    print(f"Mesures temps réel de la semaine (une station à la fois, {THREADS} en parallèle, budget {BUDGET_MIN:g} min)…")
    fait, ignorees = [0], [0]
    limite = debut + BUDGET_MIN * 60

    def une_station(code):
        if time.time() > limite:
            with verrou:
                ignorees[0] += 1
            return "IGNOREE"
        try:
            return semaine(code)
        except Exception as e:
            print(f"  ! {code} : {e}", file=sys.stderr)
            return "ECHEC"
        finally:
            with verrou:
                fait[0] += 1
                if fait[0] % 250 == 0:
                    print(f"  {fait[0]} / {len(codes)} ({round(time.time() - debut)} s, {stats['requetes']} requêtes)", flush=True)

    with ThreadPoolExecutor(THREADS) as ex:
        sem = dict(zip(codes, ex.map(une_station, codes)))
    echecs = sum(1 for v in sem.values() if v == "ECHEC")
    if ignorees[0]:
        print(f"  ⚠ budget de temps atteint : {ignorees[0]} stations sans mesure de la semaine pour cette fois")

    print("Écriture des fichiers…")
    par_dep = {}
    for s in stations:
        code = s["code_station"]
        rec = {"c": code, "n": s.get("libelle_station") or code, "r": s.get("libelle_cours_eau") or "",
               "la": round(s["latitude_station"], 5), "lo": round(s["longitude_station"], 5)}
        r = sem.get(code)
        if r and r not in ("ECHEC", "IGNOREE"):
            rec["g"] = r[0]
            rec["d"] = [r[1][0], arrondi(r[1][1])]
            rec["w"] = [[t, arrondi(v)] for t, v in r[2]]
        if code in q:
            rec["m"] = [[t, arrondi(v)] for t, v in q[code]]; rec["mg"] = "QmnJ"
        elif code in h:
            rec["m"] = [[t, arrondi(v)] for t, v in h[code]]; rec["mg"] = "HIXnJ"
        par_dep.setdefault(str(s.get("code_departement") or "?"), []).append(rec)

    maintenant = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index = {}
    for dep, liste in par_dep.items():
        liste.sort(key=lambda x: (x["r"], x["n"]))
        (sortie / "data" / "dep" / f"{dep}.json").write_text(
            json.dumps({"generated": maintenant, "dep": dep, "stations": liste}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8")
        index[dep] = {"n": len(liste), "ok": sum(1 for x in liste if "d" in x)}
    avec = sum(v["ok"] for v in index.values())
    (sortie / "data" / "index.json").write_text(
        json.dumps({"generated": maintenant, "deps": index}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (sortie / "data" / "etat.json").write_text(json.dumps({
        "generated": maintenant, "stations": len(stations), "departements": len(index), "deps_demandes": sorted(deps_voulus) if deps_voulus else None,
        "avec_mesures_recentes": avec,
        "echecs": echecs, "ignorees_budget": ignorees[0], "requetes": stats["requetes"], "erreurs_reseau": stats["echecs_reseau"],
        "duree_s": round(time.time() - debut)}, ensure_ascii=False), encoding="utf-8")

    try:                                                      # contours des départements, servis par le site lui-même
        req = urllib.request.Request(GEOJSON_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            (sortie / "data" / "departements.geojson").write_bytes(r.read())
    except Exception as e:
        print(f"  (contours non téléchargés : {e} ; la page utilisera l'adresse d'origine)", file=sys.stderr)

    print(f"Terminé en {round(time.time() - debut)} s : {len(stations)} stations, {avec} avec des mesures récentes, "
          f"{len(index)} départements, {stats['requetes']} requêtes, {echecs} stations en échec.")
    avec_donnees = sum(1 for liste in par_dep.values() for x in liste if "d" in x or "m" in x)
    if avec_donnees < SEUIL_MINI * len(stations):
        sys.exit(f"Presque aucune donnée récupérée ({avec_donnees}/{len(stations)}) : publication annulée, les anciennes données restent en ligne.")


if __name__ == "__main__":
    main()
