#!/usr/bin/env python3
"""
Collecte les mesures de Hub'Eau (API Hydrométrie) pour la France et les range
en petits fichiers JSON, un par département, que la page web lit instantanément.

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
THREADS = int(os.environ.get("THREADS", "10"))
BUDGET_MIN = float(os.environ.get("BUDGET_MIN", "50"))
PAQUET_ELAB = 50
SEUIL_MINI = 0.20
UA = "rivieres-france/1.1 (projet personnel, GitHub Actions)"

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
    """Récupère toutes les pages via `next` si présent, sinon itère sur `page`."""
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
    s = str(val).strip()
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
        requetes = [
            url("referentiel/stations", en_service=1, code_departement=dep, size=1000, fields=champs)
            for dep in sorted(deps_voulus)
        ]
        for u in requetes:
            for x in get_all_pages(u, max_pages=20):
                code = x.get("code_station")
                if code and code not in vues:
                    vues.add(code)
                    stations.append(x)
    else:
        for page in range(1, 50):
            d = get_json(
                url("referentiel/stations", en_service=1, size=2000, page=page, fields=champs)
            )
            data = d.get("data") or []
            nouvelles = [x for x in data if x.get("code_station") not in vues]
            if not nouvelles:
                break
            for x in nouvelles:
                vues.add(x["code_station"])
            stations.extend(nouvelles)
            if page == 1:
                print(f"  page 1 : {len(data)} stations reçues")

    return [
        s
        for s in stations
        if s.get("latitude_station") is not None and s.get("longitude_station") is not None
    ]


# ---- Semaine : mesures temps réel, une station à la fois ----------------------
def _lignes(code, grandeur, **extra):
    u = url(
        "observations_tr",
        code_entite=code,
        grandeur_hydro=grandeur,
        sort="desc",
        fields="code_station,date_obs,resultat_obs",
        **extra,
    )
    return get_all_pages(u, max_pages=5)


def _points(lignes):
    return sorted(
        (horodatage(l["date_obs"]), l["resultat_obs"])
        for l in lignes
        if l.get("resultat_obs") is not None and l.get("date_obs")
    )


def lire_temps_reel(code):
    """-> (grandeur, points croissants) ou (None, [])."""
    for g in ("Q", "H"):
        lignes = _lignes(code, g, timestep=60, size=200)
        if lignes:
            return g, _points(lignes)

    d = get_json(
        url(
            "observations_tr",
            code_entite=code,
            grandeur_hydro="Q,H",
            sort="desc",
            size=1,
            fields="code_station,grandeur_hydro,date_obs,resultat_obs",
        )
    )
    premier = (d.get("data") or [None])[0]
    if not premier:
        return None, []
    g = premier.get("grandeur_hydro") or "Q"
    return g, _points(_lignes(code, g, size=2500))


def semaine(code):
    """-> (grandeur, dernier [t,v], série 12 h) ou None si aucune mesure."""
    g, pts = lire_temps_reel(code)
    if not pts:
        return None
    limite = pts[-1][0] - 7 * 86400
    return g, [pts[-1][0], pts[-1][1]], espacer([p for p in pts if p[0] >= limite], 12 * 3600)


# ---- Mois : moyennes journalières (obs_elab) --------------------------------
def moyennes_journalieres(codes, grandeur_elab, depuis):
    resultat = {}

    def paquet(chunk):
        u = url(
            "obs_elab",
            code_entite=",".join(chunk),
            grandeur_hydro_elab=grandeur_elab,
            date_debut_obs_elab=depuis,
            size=5000,
            fields="code_station,date_obs_elab,resultat_obs_elab",
        )
        return get_all_pages(u, max_pages=20)

    with ThreadPoolExecutor(THREADS) as ex:
        for lignes in ex.map(lambda c: _essayer(paquet, c), list(paquets(codes, PAQUET_ELAB))):
            for l in lignes:
                if l.get("resultat_obs_elab") is not None and l.get("date_obs_elab"):
                    resultat.setdefault(l["code_station"], []).append(
                        (horodatage(l["date_obs_elab"]), l["resultat_obs_elab"])
                    )
    return {c: sorted(p) for c, p in resultat.items()}


def _essayer(fonction, argument):
    for tentative in range(2):
        try:
            return fonction(argument)
        except Exception as e:
            if tentative == 1:
                print(f"  ! échec d'un paquet : {e}", file=sys.stderr)
                return []
            time.sleep(1.5)
    return []


def arrondi(v):
    return round(v, 2) if isinstance(v, float) else v


# ---- Programme --------------------------------------------------------------
def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sortie = Path(args[0] if args else "site")
    deps_voulus = None
    if "--deps" in sys.argv:
        idx = sys.argv.index("--deps")
        if idx + 1 < len(sys.argv):
            deps_voulus = {d.strip() for d in sys.argv[idx + 1].split(",") if d.strip()}

    debut = time.time()
    (sortie / "data" / "dep").mkdir(parents=True, exist_ok=True)

    print("Liste des stations…")
    stations = lister_stations(deps_voulus)
    if deps_voulus:
        print(f"  (test limité aux départements {', '.join(sorted(deps_voulus))})")
        stations = [s for s in stations if normaliser_dep(s.get("code_departement")) in deps_voulus]

    par_code = {}
    for st in stations:
        k = normaliser_dep(st.get("code_departement"))
        par_code[k] = par_code.get(k, 0) + 1

    print(f"  {len(stations)} stations en service dans {len(par_code)} départements")
    print(
        "  plus gros départements : "
        + ", ".join(f"{k}={v}" for k, v in sorted(par_code.items(), key=lambda kv: -kv[1])[:8])
    )
    if not stations:
        sys.exit("Aucune station reçue : abandon.")

    codes = [s["code_station"] for s in stations]

    print("Moyennes journalières du mois…")
    depuis = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%d")
    q = moyennes_journalieres(codes, "QmnJ", depuis)
    manquantes = [c for c in codes if c not in q]
    h = moyennes_journalieres(manquantes, "HIXnJ", depuis) if manquantes else {}
    print(
        f"  {len(q)} stations avec débit moyen, {len(h)} avec hauteur maximale "
        f"({round(time.time() - debut)} s)"
    )

    print(
        f"Mesures temps réel de la semaine ({THREADS} en parallèle, budget {BUDGET_MIN:g} min)…"
    )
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
                    print(
                        f"  {fait[0]} / {len(codes)} ({round(time.time() - debut)} s, "
                        f"{stats['requetes']} requêtes)",
                        flush=True,
                    )

    with ThreadPoolExecutor(THREADS) as ex:
        sem = dict(zip(codes, ex.map(une_station, codes)))

    echecs = sum(1 for v in sem.values() if v == "ECHEC")
    if ignorees[0]:
        print(
            f"  ⚠ budget de temps atteint : {ignorees[0]} stations sans mesure de la semaine pour cette fois"
        )

    print("Écriture des fichiers…")
    par_dep = {}
    for s in stations:
        code = s["code_station"]
        rec = {
            "c": code,
            "n": s.get("libelle_station") or code,
            "r": s.get("libelle_cours_eau") or "",
            "la": round(float(s["latitude_station"]), 5),
            "lo": round(float(s["longitude_station"]), 5),
        }
        r = sem.get(code)
        if r and r not in ("ECHEC", "IGNOREE"):
            rec["g"] = r[0]
            rec["d"] = [r[1][0], arrondi(r[1][1])]
            rec["w"] = [[t, arrondi(v)] for t, v in r[2]]
        if code in q:
            rec["m"] = [[t, arrondi(v)] for t, v in q[code]]
            rec["mg"] = "QmnJ"
        elif code in h:
            rec["m"] = [[t, arrondi(v)] for t, v in h[code]]
            rec["mg"] = "HIXnJ"

        dep_key = normaliser_dep(s.get("code_departement"))
        par_dep.setdefault(dep_key, []).append(rec)

    maintenant = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index = {}
    for dep, liste in par_dep.items():
        liste.sort(key=lambda x: (x["r"], x["n"]))
        (sortie / "data" / "dep" / f"{dep}.json").write_text(
            json.dumps(
                {"generated": maintenant, "dep": dep, "stations": liste},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        index[dep] = {"n": len(liste), "ok": sum(1 for x in liste if "d" in x)}

    avec = sum(v["ok"] for v in index.values())
    (sortie / "data" / "index.json").write_text(
        json.dumps({"generated": maintenant, "deps": index}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    (sortie / "data" / "etat.json").write_text(
        json.dumps(
            {
                "generated": maintenant,
                "stations": len(stations),
                "departements": len(index),
                "deps_demandes": sorted(deps_voulus) if deps_voulus else None,
                "avec_mesures_recentes": avec,
                "echecs": echecs,
                "ignorees_budget": ignorees[0],
                "requetes": stats["requetes"],
                "erreurs_reseau": stats["echecs_reseau"],
                "duree_s": round(time.time() - debut),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    try:
        req = urllib.request.Request(GEOJSON_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            (sortie / "data" / "departements.geojson").write_bytes(r.read())
    except Exception as e:
        print(
            f"  (contours non téléchargés : {e} ; la page utilisera l'adresse d'origine)",
            file=sys.stderr,
        )

    print(
        f"Terminé en {round(time.time() - debut)} s : {len(stations)} stations, "
        f"{avec} avec des mesures récentes, {len(index)} départements, "
        f"{stats['requetes']} requêtes, {echecs} stations en échec."
    )
    avec_donnees = sum(1 for liste in par_dep.values() for x in liste if "d" in x or "m" in x)
    if avec_donnees < SEUIL_MINI * len(stations):
        sys.exit(
            f"Presque aucune donnée récupérée ({avec_donnees}/{len(stations)}) : "
            "publication annulée, les anciennes données restent en ligne."
        )


if __name__ == "__main__":
    main()
