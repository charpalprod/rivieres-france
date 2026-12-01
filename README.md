# Rivières de France en direct

Une carte de France des stations hydrométriques (débit et hauteur des rivières), avec pour chaque station :
la dernière mesure, la tendance sur 1 semaine (1 mesure toutes les 12 h) et sur 1 mois (moyenne de chaque jour),
un filtre par rivière, des favoris, un « mois en grand », et un petit son de métallophone.

**Comment ça marche** : toutes les heures, GitHub lance `scripts/collecter.py`, qui interroge Hub'Eau
et fabrique de petits fichiers JSON (un par département). La page `index.html` ne lit que ces fichiers :
elle s'ouvre donc presque instantanément, sans solliciter Hub'Eau à chaque visite.

## Mise en ligne sur GitHub (sans terminal)

1. Sur github.com, crée un dépôt **public** (bouton « New »), par exemple `rivieres-france`.
2. Dans le dépôt : **Add file → Upload files**, puis glisse ces fichiers : `index.html`, `README.md`
   et le dossier `scripts` (avec `collecter.py`). Valide avec **Commit changes**.
3. Crée le fichier de planification (les dossiers cachés se glissent mal) :
   **Add file → Create new file**, tape comme nom exactement `.github/workflows/collecte.yml`
   (les `/` créent les dossiers), colle le contenu du fichier `collecte.yml` fourni, puis **Commit changes**.
4. **Settings → Pages → Build and deployment → Source : GitHub Actions**.
5. Onglet **Actions** → « Collecte Hub'Eau et publication » → **Run workflow**.
   Pour un premier essai rapide, écris `48` dans la case « departements » : seule la Lozère est collectée (1 à 2 minutes).
6. Quand les deux étapes (build, deploy) sont vertes, l'adresse du site s'affiche dans l'étape « deploy »,
   de la forme `https://TON-COMPTE.github.io/rivieres-france/`.
7. Relance ensuite **Run workflow** avec la case vide : toute la France (compte 10 à 25 minutes).
   Après cela, la collecte se relance seule toutes les heures.

## Essayer chez toi (facultatif)

```
python3 scripts/collecter.py site --deps 48      # collecte la Lozère dans le dossier « site »
cp index.html site/
cd site && python3 -m http.server 8000
```
puis ouvre http://localhost:8000. **Un double-clic sur index.html ne marche plus** : la page doit être servie
par un site (GitHub Pages ou la commande ci-dessus), car elle lit des fichiers de données.

## À savoir

- **Planification** : GitHub désactive les tâches planifiées d'un dépôt public sans aucune activité depuis 60 jours.
  Il envoie un e-mail ; il suffit de réactiver le workflow (onglet Actions) ou de modifier un fichier.
- **Politesse envers Hub'Eau** : une collecte complète fait environ 6 000 requêtes. Si tu préfères espacer,
  change `cron: "20 * * * *"` en `cron: "20 */2 * * *"` (toutes les 2 heures).
- **Si la collecte échoue** (plus de 40 % d'échecs), la publication est annulée et les anciennes données restent en ligne.
  La page affiche un avertissement quand les données ont plus de 4 heures.
- **Favoris et son** sont mémorisés dans ton navigateur, pas sur le site.
- Les versions des actions GitHub (`actions/checkout@v4`, etc.) peuvent évoluer ; GitHub signale les anciennes dans les journaux.
- Tout est une première version écrite sans accès à Hub'Eau : en cas de pépin, copie les dernières lignes du journal
  de l'onglet Actions pour que je corrige.

## Sources

Données : Hub'Eau (API Hydrométrie), issues de la plateforme HYDRO Centrale / Vigicrues, Licence Ouverte.
Contours des départements : projet france-geojson. Fond de carte : IGN Géoplateforme.
