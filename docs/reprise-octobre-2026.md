# BD Watch — point de reprise (octobre 2026)

> Pour reprendre le sujet à deux (Ben + Loïc). Loïc n'a pas touché au projet depuis **juin 2026**.
> Ce document résume : l'état en juin, ce qu'on a mesuré depuis, et les décisions prises.
> Le plan détaillé est dans [`plan-steps-01-02.md`](plan-steps-01-02.md).

---

## TL;DR

Le pipeline tourne, mais **il produit peu de signal exploitable** : un run réel a donné
**11 signaux « qualifiés » sur 2996 articles, dont ~4 vraies opportunités et 2 seulement avec un nom
d'entreprise utilisable** par la suite du pipeline.

La cause n'est pas un bug, c'est le **choix d'architecture de juin** : caractériser les articles avec
des regex et des dictionnaires écrits à la main. Ça marche tant qu'on peut énumérer le monde — et on
ne peut pas.

**Décision :** remplacer la caractérisation par un LLM, mais **garder le scoring en Python**
(la matrice reste la source de vérité déterministe). Plan approuvé le 02/09, **implémentation pas
commencée**.

---

## 1. L'état en juin (ce que Loïc connaît)

| Étape | État en juin | Propriétaire |
|---|---|---|
| 01 Watch | ✅ Implémenté — Google News RSS + actusnews | Ben |
| 02 Qualify | ✅ Implémenté — matrice 3D `targeting_matrix.json` | Ben |
| 03 Contact | 🔴 Mock en dur dans le pipeline. Le module `identify_contact/` (Lusha + LLM) existe mais **n'est pas câblé** | équipe |
| 04 Draft | ✅ **Le module le plus solide du repo** — LLM + validateur indépendant | Loïc |
| 05 Review | 🟡 Règle minimale (auto_send si confidence=high et 0 flag) | équipe |

Sur `main` : 5 skills packagées, dont **`emerton-bd-orchestrator`** (Loïc, 30/06) et
`emerton-message-drafter`.

**La philosophie de step 01 en juin : « zéro token »** — c'est écrit noir sur blanc dans le CLAUDE.md
(*« RSS feeds → zéro token / Priorité absolue »*). Concrètement :

```
49 requêtes Google News + 2 flux directs
        ↓  ~2996 entrées
gate regex : « est-ce que ça ressemble à une nomination ? »
        ↓
caractérisation par regex + dictionnaires :
   entreprise ← 2 regex sur le titre
   secteur    ← scan de mots-clés, sinon dict entreprise→secteur de 447 entrées
   géographie ← scan de mots-clés
   fonction   ← 36 acronymes de poste, sinon 26 mots-clés
        ↓
step 02 : scoring matrice 3D
```

Bon réflexe de hackathon. C'est aussi la racine du problème.

---

## 2. Ce qu'on a mesuré depuis (02/09 et 22/10)

Tous les chiffres ci-dessous sont **mesurés sur les flux réels**, pas estimés.

### L'entonnoir

| Étape | Volume | Constat |
|---|---|---|
| Articles récupérés (fenêtre 60 j) | **2996** | |
| Après dédup URL | ~2700 | la dédup ne retire que **~8 %** |
| Après dédup par titre | ~2650 | **~3 %** de plus — les requêtes ramènent des articles différents, pas les mêmes |
| Après le gate regex | ~2400 | **le gate laisse passer 89,6 %** |
| Qualifiés | **11** | dont ~4 vraies opportunités |

### Les problèmes identifiés

| Problème | Pourquoi ça fait mal |
|---|---|
| **Dict entreprise→secteur de 447 entrées** | Entreprise absente du dict → `sector=unknown` → score 0.0 → **écartée silencieusement**. La taille du dict plafonne l'univers de prospects atteignable. Idem pour les 26 mots-clés de fonction (« directeur corporate affairs » n'y était pas). |
| **Valeurs non canoniques** | `_detect_dimension` renvoie le *mot-clé trouvé*, pas la valeur canonique : `agroalimentaire` au lieu de `food`, `français` au lieu de `france`. Ça viole notre propre contrat de signal — les steps 03/04 reçoivent des chaînes brutes. |
| **Aucune notion d'« opportunité »** | Le gate demande seulement « ça ressemble à une nomination ? ». Résultat : une **démission** de CFO, une nomination à une **ARS** (agence régionale de santé) et un rachat de **casino** sont passés. |
| **Le scoring masque les échecs** | `score = 1.0 si secteur==P1 sinon min(...)` → un signal food avec `function=unknown` obtient le score **maximum**. Les signaux où l'extraction a échoué remontent en tête. |
| **L'axe fonctionnel est inerte** | `fonctionnel: P1=10, P2=0, P3=0` — toutes les fonctions sont P1. L'axe ne distingue pas des priorités, il détecte juste « est-ce que l'extraction a marché ». |
| **Le gate ne filtre rien** (89,6 % de passage) | Tautologique : les requêtes sont déjà formulées « nomination… », donc redemander « est-ce une nomination ? » ne filtre rien — ça écarte juste quelques bons items au passage. |
| **Pas de dédup inter-médias, URLs opaques, zéro instrumentation** | Même nomination Burger King deux fois ; URLs Google News `CBMi…` que le step 03 ne peut pas scraper et qu'on ne peut pas vérifier à la main ; et **impossible de savoir si c'est la matrice qui est trop stricte ou l'extraction qui perd tout**. |
| **`company=unknown` sur ~45 % des signaux** | Les 2 regex d'extraction échouent dès qu'il n'y a pas de préposition (« Volkswagen **nomme** X », « Agroalimentaire. **Nexira** se renforce »). |

### La nouvelle source : LADN

`https://data.ladn.eu/category/blog/nominations/feed/` — trouvée par Ben, testée et re-vérifiée
le 22/10 : **190 entrées sur 19 pages**, la plus récente datant du jour même.

| | Google News (actuel) | LADN |
|---|---|---|
| Précision | ~10 % des entrées sont utiles | **curé : chaque entrée EST une nomination** |
| Titres | bruités, suffixés du média, tronqués | propres : personne + verbe + rôle + entreprise |
| Dates | date de *re-surfaçage* Google | vraies `pubDate` |
| URLs | redirections opaques `CBMi…` | **URLs directes** (step 03 peut les scraper) |
| Historique | — | **~11 mois** via pagination `?paged=N` |
| Volume | ~2996 / 60 j | **~2,8 / semaine** |

Vraiment multi-secteur (aujourd'hui : publicité, transport, courtage en assurance, VC) — ce qui
compte depuis qu'on a abandonné le périmètre food-only.

**Limite :** 2,8/semaine contre un objectif de 5–30/semaine → il faut **4 à 10 sources curées de ce
type**, pas une seule. Piste non explorée : **nominations.fr** (payant, partenariat Les Echos).

Noté au passage : un flux actusnews renvoie désormais une erreur de parse (0 entrée).

---

## 3. Les décisions prises

| Décision | Pourquoi |
|---|---|
| **Option B : le LLM caractérise, Python score** | Le LLM sait que Nexira est un ingrédientiste sans qu'on l'énumère. Mais les *priorités* (la matrice) restent du config déterministe : c'est notre surface de réglage, et celle dont on discutera avec Ugo. Même entrée → même score, que ça tourne depuis une skill ou un cron. |
| **Les valeurs canoniques autorisées sont injectées depuis la matrice dans le prompt** | Le modèle ne *peut pas* renvoyer une valeur non scorable. Tue structurellement le problème `agroalimentaire` vs `food`. |
| **La règle « est-ce une opportunité ? » devient du texte de prompt, pas du code** | Nomination oui / démission non / secteur public ok / pas de micro-caps / séniorité jugée. Ugo peut changer la règle métier sans toucher au Python. |
| **Supprimer le gate regex** | Mesuré inutile (89,6 %). Le volume est contrôlé autrement : fenêtre de lookback + **seen store** (ne jamais repayer deux fois le même article) + plafond dur. |
| **Cascade LLM en 2 étages** | Tri rapide et pas cher sur tout, extraction riche seulement sur les survivants. |
| **Ajouter LADN, garder tous les flux existants** | Le registre de providers existe déjà dans `press.py` — ajouter une source = ajouter une fonction. |
| **Extraire le nom de la personne** | **Le plus gros gain d'intégration pour le moins de travail** (voir §4). |
| **Un seul CLI** (`collect / triage / characterize / qualify / run`) | Remplace 3 points d'entrée qui divergent déjà. |
| **Cross-secteur**, plus food-only | Le tiering sectoriel reste à trancher (voir §5). |

### Le coût, puisque c'était la question

Mesuré : **56 tokens par candidat**. Backfill initial ≈ **0,40 $** (one-shot), run hebdo ≈ un dixième.
**C'est le fetch (7 min) qui domine un run, pas le LLM.**

---

## 4. Ce qui concerne Loïc directement

**Deux bugs dans ton code ont été corrigés** (branche locale `fix/p0-green-suite`, **non pushée**) :

1. **`feeders.py` était cassé.** Ben avait ajouté 3 champs obligatoires à `Trigger` ; `feeders.py`
   n'a jamais été mis à jour → `TypeError` qui tuait les deux feeders et `pipeline.run()`.
   La suite de tests était rouge : **4 failed + 23 errors → maintenant 46 passed**.
2. **`_enum_value()` dans `step04_draft.py`.** Nos enums héritent de `str`, donc le garde
   `isinstance(x, str)` les attrapait et renvoyait le membre lui-même. `str.format` l'affichait
   `Relationship.EXISTING_CLIENT` au lieu de `existing_client` — **des noms de types Python
   fuyaient dans chaque prompt LLM**.

**Le plan ne touche pas au step 04.** `bd-watch draft` est explicitement **hors périmètre** : le
drafting reste ta skill packagée, le CLI ne doit pas réimplémenter tes règles.

**Le gain d'intégration à connaître :** `identify_contact` teste déjà `SignalInput.context.named_person`
— quand il est renseigné, il **saute la recherche Lusha** et résout directement la personne nommée.
Le step 01 de juin jetait cette information. En l'extrayant, le step 03 passe de « chercher une
personne plausible » à « résoudre cette personne ». Un champ, beaucoup de précision gagnée.

Autres corrections du même lot : step 01 ne fabrique plus de faux signal (« Acme Retail / Marie
Dupont » quand les sources ne rendaient rien — ça contredisait le « never invent a signal » de toutes
nos SKILL.md), step 02 lève une erreur au lieu de renvoyer `{}` en silence, et les `result_*.json`
sont gitignorés (le step 03 écrivait de vrais emails et URLs LinkedIn **dans `src/`**).

---

## 5. Ce qui est en attente

| Sujet | Statut |
|---|---|
| **Tiering sectoriel** | À trancher Ben + Ugo. Proposition : P1 = `food`, `life_sciences`, `assurance` / P2 = `defense`, `banque_finance`, `retail`, `luxe` / P3 = reste. **Hypothèse à confirmer : « science » = life sciences.** |
| **Commits P0** | 2 commits locaux sur `fix/p0-green-suite`, **jamais pushés**. `origin/main` n'a pas bougé depuis le 30/06. |
| **Clés API** | `ANTHROPIC_API_KEY` **vide**. `DATABRICKS_*` et `LUSHA_API_KEY` renseignées → le chemin API passe par Databricks. |
| **Sources supplémentaires** | Il en faut 4–10 de type LADN. Piste : nominations.fr. |
| **Implémentation** | **Pas commencée.** Le plan est découpé en 5 chantiers, voir [`plan-steps-01-02.md`](plan-steps-01-02.md). |

---

## 6. Par où reprendre

1. Pusher la branche `fix/p0-green-suite` (suite verte + 2 bugs corrigés) — débloque tout le reste.
2. Trancher le tiering sectoriel avec Ugo.
3. Attaquer le chantier 1 du plan (les contrats `Candidate` / `EnrichedSignal`), qui conditionne
   les suivants.
