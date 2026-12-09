# GRID : moteur tarifaire SENELEC unique et paramètres datés

Ce document décrit le lot 1 du dossier « EnerTrack — Améliorations v1.1 ». Il couvre les exigences TR-02, TR-03, TR-07 (en partie), HA-01, HA-05, CE-01, CE-06, CE-07, CE-08, CE-09 et CE-19.

## Moteur : `billing/senelec_engine.py`

La certification (`certification/services/billing_check.py`) et l'estimation (`estimation/tasks.py`) appellent la même fonction pure : `calculer_htva(quantités, tarif, paramètres)`.

L'aiguillage se fait par le code tarif :

| Segment | Codes tarif | Postes calculés |
|---|---|---|
| Clients spéciaux | PGP, PFP, DGP, MTCU, MTG, MTLU, HTG, HTS, EP | K1/K2, majoration transformateur, prime fixe × PS, pénalité de dépassement × 1,5, cos φ, TCO, redevance |
| Clients généraux BT | DPP, DMP, PPP, PMP | Trois tranches dont les largeurs (base 60 jours) sont proratisées puis tronquées, TCO, redevance |

Tout autre code donne « Type de tarif non pris en charge ». Un tarif introuvable donne « Tarif introuvable ». Dans les deux cas, le montant est `None` (non calculable). Il n'y a plus de calcul avec des tarifs à 0.

Règles vérifiées sur les factures SENELEC importées (1 808 factures) :

- **Majoration transformateur** :
  - formule : αa × (K1 + K2 + rappels) + βa × H1, avec H1 lu sur la facture (`conso_h1`) ;
  - le résultat est arrondi au kWh, puis réparti au prorata K1/K2 ;
  - aucune majoration au-delà du dernier palier de la table (650 kVA), ni sur une pièce de rappel seul.
- **Barème cos φ** : il s'applique au cos φ arrondi à 2 décimales. Valeurs mesurées : 1,00 → −3,75 % ; 0,99 → −3 % ; 0,98 → −2,25 % ; 0,97 → −1,5 % ; 0,96 → −0,75 % ; 0,80–0,95 → 0 ; 0,70–0,74 → +10 %, etc.
- **Redevance BT** : DPP et PPP 429 FCFA par mois, DMP et PMP 1 427 FCFA par mois, proratisées au nombre de jours.

La TVA n'est pas calculée : elle attend la décision D2.

Résultat sur les 1 808 factures : le HT imprimé est reproduit à 0,1 % près sur environ 94 % des factures, contre moins de 2 % avec l'ancien calcul.

## Paramètres datés : `billing.GridParameter`

- **Contenu d'une ligne** : une clé, une valeur JSON, une date de début, une date de fin facultative et une source.
- **Valeur en vigueur** : `get_params(date)` retient, pour chaque clé, la ligne valide à la date de la période la plus récemment commencée.
- **Repli** : si la table est vide ou inaccessible, le code utilise `DEFAULT_PARAMS`.
- **Initialisation** : la migration `billing/0017` sème la table avec les valeurs actuelles.
- **Admin Django** : on ajoute une nouvelle version datée. On ne modifie ni ne supprime une version existante.

| Clé | Rôle | Valeur initiale |
|---|---|---|
| `SEUIL_VARIATION_MONTANT_PCT` | Seuil « montant non cohérent » (D1 : 5 ou 7) | 7 |
| `SEUIL_CERTIF_MESURE` | \|mesure / facturé − 1\| maximal pour certifier | 0,05 |
| `SEUIL_ANALYSE_MESURE` | Au-delà : « Mesure à vérifier » | 0,50 |
| `SEUIL_INCOHERENCE_RATIOS` | \|ratio période − ratio 30 j\| maximal | 0,50 |
| `JOURS_DERNIERE_FACTURE_ANCIENNE` | Alerte du monitoring des sites | 60 |
| `BAREME_COSPHI`, `PERTES_TRANSFO`, `REDEVANCE_MENSUELLE`, `TRANCHES_BT_60J`, `TCO_POLICES`, `TCO_TAUX`, `PENALITE_DEPASSEMENT_COEF`, `POLICES_CLIENT_*` | Tables du moteur | voir la migration |

## Reste à obtenir (dossier v1.1)

- **Grille CRSE 2026 et historique daté** (DA-02). La table `TariffRate` ne contient qu'une seule période, et les factures récentes montrent une prime fixe PGP à environ 2 898 FCFA/kW contre 2 868 FCFA dans la grille.
- **Table officielle des pertes** (DA-03).
- **Tension de raccordement par site** (DA-05), pour que le critère de la TCO soit la tension et non le sigle.
- **Redevance PPP** : 429 ou 1 427 FCFA selon le type de comptage (DA-01).
