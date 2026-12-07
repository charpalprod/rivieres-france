#!/usr/bin/env python3
"""
Calcule, pour chaque station, la courbe « moyenne des 10 dernières années » (débit moyen journalier, QmnJ).

Les résultats sont rangés dans de petits fichiers  <dossier>/dep/<département>.json  (une courbe de 73 points par station,
un point tous les 5 jours, lissée sur ±3 jours). La page les lit à l'ouverture d'un département : plus aucun calcul à refaire.

Le calcul est INCRÉMENTAL, jour après jour :
  - une station jamais calculée l'est en priorité ;
  - une station dont la moyenne a plus de 45 jours est recalculée (elle bouge très peu) ;
  - une station sans débit journalier n'est revérifiée que tous les 60 jours ;
  - le travail s'arrête au bout de BUDGET_MIN minutes et reprend le lendemain là où il s'est arrêté ;
  - les moyennes déjà calculées ne sont jamais effacées.

Utilisation :  python3 scripts/climatologie_jour.py clim [--deps 48,30]
Bibliothèque standard uniquement.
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
from datetime import datetime, timezone
from pathlib import Path

API = os.environ.get("HUBEAU_API", "https://hubeau.eaufrance.fr/api/v2/hydrometrie").rstrip("/")
THREADS = int(os.environ.get("THREADS", "6"))
BUDGET_MIN = float(os.environ.get("BUDGET_MIN", "40"))
ELAB_MAX = int(os.environ.get("ELAB_MAX", "20000"))            # taille maximale d'une réponse de l'API
PAQUET = int(os.environ.get("PAQUET", "5"))                    # 5 stations x 3 653 jours = 18 265 lignes < 20 000
ANNEES = int(os.environ.get("ANNEES", "10"))
MIN_ANNEES = 3
RAFRAICHIR = 45 * 86400
RECONTROLE_VIDE = 60 * 86400
ALERTE_VIDE = int(os.environ.get("ALERTE_VIDE", "40"))         # 40 stations traitées sans aucune donnée : anomalie, on n'enregistre rien
CUM = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
UA = "rivieres-france/2.0 (climatologie journalière)"
verrou = threading.Lock()
requetes = [0]
sans_date_fin = [False]


def get_json(url, essais=4):
    derniere = None
    for i in range(essais):
        with verrou:
            requetes[0] += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                corps = r.read()
            return json.loads(corps) if corps.strip() else {"data": []}
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                raise
            derniere = e
        except Exception as e:
            derniere = e
        time.sleep(2 * (2 ** i))
    raise derniere


def lister_stations():
    champs = "code_station,code_departement"
    vues, stations = set(), []
    for page in range(1, 400):
        d = get_json(f"{API}/referentiel/stations?" + urllib.parse.urlencode(
            {"en_service": 1, "size": 5000, "page": page, "fields": champs}, safe=","))
        data = d.get("data") or []
        nouvelles = [x for x in data if x.get("code_station") not in vues]
        if not nouvelles:
            break
        vues.update(x["code_station"] for x in nouvelles)
        stations += nouvelles
    return stations


def lire(codes, annee):
    """Débits moyens journaliers des ANNEES années complètes précédentes. Réponse pleine = peut-être tronquée : on coupe en deux."""
    params = {"code_entite": ",".join(codes), "grandeur_hydro_elab": "QmnJ", "date_debut_obs_elab": f"{annee - ANNEES}-01-01",
              "size": ELAB_MAX, "fields": "code_station,date_obs_elab,resultat_obs_elab"}
    if not sans_date_fin[0]:
        params["date_fin_obs_elab"] = f"{annee - 1}-12-31"
    try:
        d = get_json(f"{API}/obs_elab?" + urllib.parse.urlencode(params, safe=","))
    except urllib.error.HTTPError:
        if "date_fin_obs_elab" not in params:
            raise
        sans_date_fin[0] = True                                  # l'API refuse la date de fin : on s'en passe (et l'année en cours sera ignorée au calcul)
        return lire(codes, annee)
    lignes = d.get("data") or []
    if len(lignes) >= ELAB_MAX and len(codes) > 1:
        m = len(codes) // 2
        return lire(codes[:m], annee) + lire(codes[m:], annee)
    return lignes


def idx_jour(d):
    jour = 28 if (d.month == 2 and d.day == 29) else d.day       # le 29 février compte comme le 28
    return CUM[d.month - 1] + jour - 1


def date_utc(texte):
    d = datetime.fromisoformat(texte.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def arrondi(v):
    return round(v, 1) if abs(v) < 100 else round(v)


def calculer(lignes, annee):
    """-> (73 valeurs, nombre d'années) ou None. Moyenne par jour de l'année, lissée sur ±3 jours, 1 point tous les 5 jours."""
    listes = [[] for _ in range(365)]
    annees = set()
    for l in lignes:
        v = l.get("resultat_obs_elab")
        if v is None:
            continue
        d = date_utc(l["date_obs_elab"])
        if d.year >= annee:
            continue                                             # l'année en cours n'entre pas dans la moyenne
        listes[idx_jour(d)].append(v)
        annees.add(d.year)
    if len(annees) < MIN_ANNEES:
        return None
    echantillon = []
    for k in range(0, 365, 5):
        x = []
        for dj in range(-3, 4):
            x += listes[(k + dj) % 365]
        echantillon.append(arrondi(sum(x) / len(x)) if len(x) >= 6 else None)
    return echantillon, len(annees)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    sortie = Path(args[0] if args else "clim")
    deps_voulus = set(sys.argv[sys.argv.index("--deps") + 1].split(",")) if "--deps" in sys.argv else None
    debut = time.time()
    maintenant = int(debut)
    annee = datetime.fromtimestamp(maintenant, timezone.utc).year
    dossier = sortie / "dep"
    dossier.mkdir(parents=True, exist_ok=True)

    existant = {}                                                # code -> entrée {v, a, t}
    for f in dossier.glob("*.json"):
        try:
            existant.update(json.loads(f.read_text(encoding="utf-8")).get("stations", {}))
        except Exception:
            pass
    print(f"Moyennes déjà calculées : {len(existant)} stations")

    stations = lister_stations()
    if deps_voulus:
        stations = [s for s in stations if str(s.get("code_departement")) in deps_voulus]
    dep_de = {s["code_station"]: str(s.get("code_departement") or "?") for s in stations}
    print(f"{len(stations)} stations en service")
    if not stations:
        sys.exit("Aucune station reçue : abandon, les moyennes existantes sont conservées.")

    def a_faire(code):
        e = existant.get(code)
        if e is None:
            return 0                                             # jamais calculée : en premier
        age = maintenant - e.get("t", 0)
        if e.get("v") and age > RAFRAICHIR:
            return 1 + age
        if not e.get("v") and age > RECONTROLE_VIDE:
            return 1 + age
        return None
    ordre = sorted((c for c in dep_de if a_faire(c) is not None), key=lambda c: (a_faire(c), c))
    print(f"{len(ordre)} stations à calculer (budget {BUDGET_MIN:g} min)")
    if not ordre:
        return

    limite = debut + BUDGET_MIN * 60
    paquets = [ordre[i:i + PAQUET] for i in range(0, len(ordre), PAQUET)]

    def traiter(chunk):
        if time.time() > limite:
            return None
        try:
            lignes = lire(chunk, annee)
        except Exception as e:
            print(f"  ! paquet ignoré : {e}", file=sys.stderr)
            return None
        par = {}
        for l in lignes:
            par.setdefault(l.get("code_station"), []).append(l)
        return {c: calculer(par.get(c, []), annee) for c in chunk}

    traitees = avec = 0
    with ThreadPoolExecutor(THREADS) as ex:
        for res in ex.map(traiter, paquets):
            if not res:
                continue
            for code, r in res.items():
                traitees += 1
                if r:
                    avec += 1
                    existant[code] = {"v": r[0], "a": r[1], "t": maintenant}
                else:
                    existant[code] = {"v": None, "t": maintenant}
    print(f"{traitees} stations traitées, {avec} avec une moyenne, {requetes[0]} requêtes, {round(time.time() - debut)} s")
    if traitees >= ALERTE_VIDE and avec == 0:
        sys.exit("Aucune moyenne trouvée alors que de nombreuses stations ont été interrogées : anomalie, rien n'est enregistré.")

    par_dep = {}
    for code, e in existant.items():
        dep = dep_de.get(code)
        if dep:
            par_dep.setdefault(dep, {})[code] = e
    ecrits = 0
    for dep, entrees in par_dep.items():
        f = dossier / f"{dep}.json"
        try:
            ancien = json.loads(f.read_text(encoding="utf-8")).get("stations", {}) if f.exists() else {}
        except Exception:
            ancien = {}
        fusion = {**ancien, **entrees}                           # on ne perd jamais une moyenne déjà calculée
        f.write_text(json.dumps({"generated": datetime.fromtimestamp(maintenant, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                 "annees": ANNEES, "stations": fusion}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        ecrits += 1
    print(f"{ecrits} fichiers de départements écrits")


if __name__ == "__main__":
    main()
