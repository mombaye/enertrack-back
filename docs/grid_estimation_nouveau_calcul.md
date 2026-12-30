# Estimation GRID : nouveau calcul (v1.2.1), à côté du calcul en vigueur

Ajouté le 30/12/2026, **pour comparaison seulement**. La consommation retenue, le montant, le score et la validation de la
provision restent ceux de l'algorithme v1.1.1. La bascule attend l'accord de l'Energy Desk.

## Règle (`estimation/algo_v12.py`)

| Méthode | Quand | Valeur |
|---|---|---|
| M2 | compteurs Grid et AC réguliers face aux factures, et d'accord à 10 % | moyenne des deux |
| M1 | un seul compteur régulier (ou deux en désaccord : le plus régulier) | mesure × rapport du site |
| MF | compteur moins régulier (±10 %), à 15 % au plus de la dernière facture | moyenne compteur / facture |
| F | pas de compteur utilisable | dernière facture, ramenée aux jours du mois ; moyenne des 3 dernières en cas de rattrapage |
| — | aucune facture passée | n.d. |

Rapport du site = médiane de facture ÷ mesure sur les 3 dernières périodes (20 jours de mesure au moins) ; régulier = 2 périodes au
moins, chaque rapport à ±5 % de la médiane. Une mesure corrigée hors de 0,5 à 2 fois la dernière facture est écartée. Un index du
compteur AC revenu en arrière dans le mois écarte ce compteur. Paramètres `V12_*`, modifiables par `GridParameter`.

**Rattrapage** (`V12_RATTRAPAGE`, 10 %) : les deux dernières factures s'écartent de la précédente en sens opposés. Vu en décembre 2025
et janvier 2026 sur environ 700 sites (+17 % puis −25 %, compteur AC inchangé).

L'onglet « Méthode calcul conso » explique les deux calculs, ce qui change, puis le calcul proposé et ses raisons, pour relecture par
le Grid Manager. Les seuils affichés viennent du serveur (`seuils` de `GET /api/estimation/batches/{id}/nouveau-calcul/`), donc de
`GridParameter`. Les résultats par mois viennent de `GET /api/estimation/batches/justesse/` (12 derniers mois estimés, factures
certifiées). **Proposition** : le nouveau calcul pour les sites qui ont une facture, le calcul en vigueur pour les autres. Elle
disparaît de l'écran si le nouveau calcul n'est plus le plus juste.

La **justesse attendue** est la part des sites de même situation tombés à ±10 % de leur facture (août à octobre 2026).

## Résultat mesuré (sites à ±10 % de la facture Senelec)

Sortie de prod du 30/12/2026, factures certifiées, version 1.2 (avant la règle de rattrapage). De janvier à juin, le calcul en vigueur est
celui d'avant l'algorithme v1.

| Mois 2026 | Calcul en vigueur | Nouveau calcul |
|---|---|---|
| Janvier | 42 % | 48 % |
| Février | 76 % | 58 % |
| Mars | 65 % | 84 % |
| Avril | 66 % | 89 % |
| Mai | 67 % | 89 % |
| Juin | 62 % | 90 % |
| Juillet | 86 % | 91 % |
| Août | 84 % | 90 % |
| Septembre | 84 % | 89 % |
| Octobre | 83 % | 90 % |

Règle de rattrapage, rejeu local sur toutes les factures (janvier 2025 à février 2026) : février 2026 53 → 79 %, les autres mois
entre −1,1 et +1,6 point ; octobre 2026 87,1 → 86,8 %.

## Sources Snowflake (lecture seule)

- Compteur Grid : `GRID_REPORT` ; compteur AC et reculs d'index : `AC_METER`.
- Load du site : `AVERAGE_LOAD.LOAD_W`, moyenne du mois (`LOAD_DC`). Le fichier PWM importé ne sert plus que si Snowflake n'a rien.
  Ce load sert au calcul en vigueur : contrôle de l'ACM et sites estimés par la puissance.
- Un code de site saisi en minuscules est aussi cherché dans son écriture normale.

## Cible Aktivco et cartes « sites par source »

- La cible vient du catalogue « Redevance et Cible Aktivco » (`FinancialFeeRule`), comme dans Suivi Conso
  (`estimation/services/cibles.py`). Avant le 30/12/2026, l'estimation la cherchait dans `GridTargetRule` : aucun site trouvé.
- Load utilisé : celui du mois, sinon celui du référentiel, sinon le dernier connu (12 mois au plus).
  Ce dernier cas est montré et signalé, mais ne sert pas à estimer tant que la règle n'est pas validée.
- `GET /api/estimation/batches/{id}/sources/` donne, par source, les sites qui ont la donnée et les sites estimés avec. La cible y est
  relue dans le catalogue : elle est donc juste aussi pour les lots calculés avant la correction.
- Lots d'avant l'algorithme v1 (janvier à juin 2026) : seule la source utilisée était enregistrée. Les compteurs et la facture relus par
  `comparer_nouveau_calcul --enregistrer` complètent leurs comptes ; le calcul théorique, jamais fait, reste « n.d. ».

## Où le voir

- Écran : Estimation → onglet « Nouveau calcul » ; fiche d'un site. API : `GET /api/estimation/batches/{id}/nouveau-calcul/`.
- Avant un lancement : `GET /api/estimation/batches/factures-m1/?year=&month=` compte les factures du mois précédent absentes.
- Mois déjà estimés, sans les relancer : `python manage.py comparer_nouveau_calcul --de 2026-07 --a 2026-11 --enregistrer`.
