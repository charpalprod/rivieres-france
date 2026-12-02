#!/usr/bin/env python3
"""
Évite qu'une collecte partielle n'efface le reste du site.

Chaque publication GitHub Pages REMPLACE tout le site par le contenu du dossier « site ».
Si une collecte ne couvre que quelques départements (test, budget de temps dépassé, échec partiel),
les autres départements disparaîtraient. Ce script, lancé APRÈS la collecte, retélécharge sur le site déjà
publié les fichiers des départements absents de la collecte, et les remet dans « site/data ».

Utilisation :  SITE_URL=https://compte.github.io/depot python3 scripts/conserver_existant.py site
(Bibliothèque standard uniquement. Garde-fou : si l'ancien site est illisible ET que la collecte est partielle,
le script échoue exprès pour que rien ne soit publié et que l'ancien site reste en ligne.)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

UA = "rivieres-france/1.0 (conservation des données publiées)"
SEUIL_COMPLET = 20      # une collecte de moins de 20 départements est « partielle » : elle ne doit pas écraser le site


def telecharger(url, essais=3):
    """Octets du fichier, ou None s'il n'existe pas (404). Contourne le cache du CDN avec un paramètre horaire."""
    derniere = None
    for i in range(essais):
        try:
            req = urllib.request.Request(f"{url}?t={int(time.time())}", headers={"User-Agent": UA, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            derniere = e
        except Exception as e:
            derniere = e
        time.sleep(2 * (i + 1))
    raise derniere


def main():
    sortie = Path(sys.argv[1] if len(sys.argv) > 1 else "site")
    base = (os.environ.get("SITE_URL") or (sys.argv[2] if len(sys.argv) > 2 else "")).rstrip("/")
    if not base:
        print("SITE_URL absent : rien à conserver."); return
    data = sortie / "data"
    (data / "dep").mkdir(parents=True, exist_ok=True)
    chemin_index = data / "index.json"
    nouveau = json.loads(chemin_index.read_text(encoding="utf-8")) if chemin_index.exists() else {"generated": None, "deps": {}}
    partielle = len(nouveau.get("deps", {})) < SEUIL_COMPLET

    def impossible(raison):
        """Ancien site illisible : une collecte complète peut se publier seule, pas une collecte partielle."""
        if partielle:
            sys.exit(f"ARRÊT : {raison}. La collecte ne couvre que {len(nouveau.get('deps', {}))} départements : la publier "
                     f"effacerait le reste du site. Publication annulée, l'ancien site reste en ligne. "
                     f"Relance « Run workflow » avec la case vide (collecte complète) ou réessaie plus tard.")
        print(f"{raison} ; la collecte est complète ({len(nouveau.get('deps', {}))} départements), publication normale.")

    try:
        brut = telecharger(f"{base}/data/index.json")
    except Exception as e:
        impossible(f"site déjà publié injoignable ({e})"); return
    if brut is None:
        impossible(f"aucun fichier {base}/data/index.json trouvé (premier déploiement, ou adresse du site différente)"); return
    try:
        ancien = json.loads(brut).get("deps", {})
    except Exception as e:
        impossible(f"ancien index illisible ({e})"); return

    deps_neufs = nouveau.setdefault("deps", {})
    a_garder = [d for d in ancien if not (data / "dep" / f"{d}.json").exists()]

    def recuperer(dep):
        try:
            contenu = telecharger(f"{base}/data/dep/{dep}.json")
        except Exception as e:
            print(f"  ! département {dep} non récupéré : {e}", file=sys.stderr); return None
        if contenu is None:
            return None
        (data / "dep" / f"{dep}.json").write_bytes(contenu)
        return dep

    with ThreadPoolExecutor(6) as ex:
        gardes = [d for d in ex.map(recuperer, a_garder) if d]
    for d in gardes:
        deps_neufs[d] = ancien[d]
    if gardes:
        chemin_index.write_text(json.dumps(nouveau, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    for nom in ("departements.geojson",):                      # contours : à conserver s'ils n'ont pas pu être retéléchargés
        if not (data / nom).exists():
            try:
                c = telecharger(f"{base}/data/{nom}")
                if c:
                    (data / nom).write_bytes(c)
            except Exception:
                pass

    neufs = len([d for d in deps_neufs if d not in gardes])
    print(f"Conservé depuis le site publié : {len(gardes)} départements ({', '.join(sorted(gardes)[:12])}{'…' if len(gardes) > 12 else ''}). "
          f"Mis à jour par cette collecte : {neufs}.")


if __name__ == "__main__":
    main()
