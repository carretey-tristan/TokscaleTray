# Tokscale Tray

Icône systray Windows et panneau natif pour suivre en temps réel ses coûts, tokens et limites d'abonnement IA (Claude Desktop / Claude Code, Codex / ChatGPT, OpenCode, Antigravity).  
Lit directement les données locales ; les seuls appels réseau concernent la table de prix LiteLLM (quotidienne) et les endpoints de limites ci-dessous.

## Lancement

```bat
pip install -r requirements.txt
cd reader && cargo build --release && cd ..
run.bat
```

La compilation Rust est optionnelle : sans `reader/target/release/tokscale-reader.exe`, l'application utilise les lecteurs Python (mêmes données, ~20× plus lent).

## Fonctionnalités

- **Icône systray** (dessinée pour les 16 px de la barre des tâches : sans tuile, chiffres gras les plus grands possibles — condensés à trois caractères —, en blanc ou sombre selon le thème de la barre des tâches, avec une jauge pleine largeur dessous, lissée 4×) :
  - peut afficher le coût du jour (jauge : limite la plus utilisée), la limite la plus utilisée, celle d'Antigravity, la plus haute d'un client (Claude, ChatGPT, Antigravity · Gemini…) ou une fenêtre précise (Claude 5 h, ChatGPT semaine…), en % utilisé ou restant ;
  - la jauge prend la couleur d'accent à partir de 50 % utilisé, et passe au rouge à 80 % ;
  - sélectionnable dans *personnaliser → icône* (avec aperçu en direct) ou via le menu clic droit ; sous 1 $, le mode coût affiche le logo Tokscale ;
  - **survol** : coût et tokens du jour + limites affichées (raccourci automatiquement pour tenir dans les 127 caractères de Windows).

- **Panneau natif** (clic sur l'icône — Tkinter dans le processus du tray, ouverture en ~40 ms, sans navigateur) :
  - **Flamme de série** à côté du logo : jours consécutifs d'activité sur tout l'historique (allumée dès que la journée est active, grise tant qu'elle reste à maintenir) ;
  - **Montant & tokens** sur aujourd'hui / 7 / 30 / 90 jours / tout, avec variation par rapport à la période précédente *à la même heure*, économies du cache et détail entrée / sortie / cache ;
  - **Graphique d'activité** par heure / jour / semaine : barre courante en couleur d'accent, ligne pointillée pour la moyenne des créneaux actifs, écrêtage des pics extrêmes (1,6× le 90ᵉ percentile avec encoche), axe temporel adapté. La molette permet de remonter tout l'historique (par sixième de période). En dessous : pic, moyenne active et total en $ et tokens ;
  - **Limites d'abonnement** (Claude, ChatGPT, Antigravity) en mode *utilisé ⇄ restant*, avec repère de rythme régulier et avertissement *« vide vers … à ce rythme »* ;
  - **Répartition** par client, modèle, projet ou session : 6 lignes par défaut, *+ N autres* pour déplier selon la hauteur d'écran, défilement à la molette, détail complet au survol ;
  - s'ouvre immédiatement sur les chiffres en mémoire, se rafraîchit chaque minute tant qu'il est ouvert ; *↻ maj* recharge tout (et *↻* à côté de *limites* uniquement les limites) ; se ferme au clic extérieur, avec `Échap` ou par un second clic sur l'icône.

- **Animations** : ouverture en fondu glissé, compteurs et barres animés, transitions fluides entre périodes et onglets (~60 fps, ~6 ms/frame, 0 % CPU au repos).

- **Notifications Windows** : alerte toast lorsqu'une limite live franchit 80 % puis 95 % (une fois par fenêtre) ; activable depuis le menu clic droit ou *personnaliser → limites*.

- **Personnaliser** (bouton en bas du panneau, 4 onglets) :
  - *panneau* : afficher / masquer et réordonner les blocs (↑ ↓), taille du texte (90–130 %), largeur, nombre de lignes de répartition (4 / 6 / 10), animations, et **lancer au démarrage** de Windows (aussi dans le menu clic droit ; inscrit dans `HKCU\...\Run` et nettoie un éventuel ancien raccourci du dossier Démarrage) ;
  - *couleurs* : fond automatique (thème Windows / sombre / clair) ou 11 dégradés doux (*graphite, nuit, océan, forêt, ardoise, prune, braise, aube, papier, brume, sable*) et 6 couleurs d'accent (*ambre, vert, turquoise, bleu, violet, rose*). Tous les textes respectent un contraste ≥ 4,5:1 (WCAG AA, vérifié par `test_tray.py`) ;
  - *limites* : affichage *utilisé / restant*, 4 styles (*séparées*, *une barre*, *anneaux* façon Apple Fitness, *compact*), alertes Windows, et masquage individuel par client/fenêtre ;
  - *icône* : aperçu en direct, choix de la métrique affichée et fréquence d'actualisation automatique (1 / 2 / 5 / 15 min, également dans le menu clic droit ; les limites sont interrogées au plus toutes les 5 min).

- **Préférences** : enregistrées dans `settings.json` (partagé entre l'icône, l'infobulle et le panneau). Chaque valeur est validée à la lecture (repli sur les valeurs par défaut si invalide).

- **Démarrage Windows** : interrupteur intégré *Lancer au démarrage* (registre `HKCU\...\Run`). Le script `install_startup.bat` reste disponible si besoin pour créer un raccourci dans le dossier Démarrage.

- **Exécutable autonome (`TokscaleTray.exe`)** :
  ```bat
  python -m pip install pyinstaller
  python build_exe.py
  ```
  Génère un fichier unique sans console embarquant `tokscale-reader.exe` et l'icône Tokscale. `settings.json` et les caches restent à côté de l'`.exe` (`data.APP_DIR`).

## Empreinte mémoire

~18 Mo de mémoire privée au repos (~28 Mo après ouverture de toutes les périodes et onglets). Chaque rafraîchissement tourne dans un sous-processus éphémère (`data.refresh_isolated`, ~0,26 s) afin que le heap CPython soit rendu à Windows dès la lecture terminée. Les entrées de prix utilisées sont mises en cache dans `prices_models.json` (sans relire les ~9 Mo de la table LiteLLM à chaque cycle) et l'historique passé dans `history_cache.json`. À la fermeture du panneau, les images et formes sont libérées (`data.trim_memory`).

## Fichiers

| Fichier | Rôle |
|---------|------|
| `data.py` | Lecteurs locaux, pricing LiteLLM, limites d'abonnement (avec auto-refresh OAuth Claude), préférences et démarrage Windows |
| `tokscale_tray.py` | Icône systray, infobulle, menu clic droit et notifications |
| `panel.py` | Panneau natif (Canvas Tkinter dans le processus du tray) et page *personnaliser* |
| `reader/` | Lecteur Rust pour Claude, Codex et Antigravity (lecture parallèle + cache `reader_cache.json`) |
| `build_exe.py` | Build PyInstaller de `TokscaleTray.exe` (icône + lecteur Rust intégré) |
| `test_tray.py` | Suite d'auto-vérification (pricing, parité Rust/Python, limites, réglages, contrastes WCAG AA, démarrage Windows) |

## Sources de données

| Client | Source locale |
|--------|---------------|
| OpenCode (modèles locaux) | `~/.local/share/opencode/opencode.db` |
| OpenCode (Claude), Claude Desktop, Claude Code | `~/.claude/projects/**/*.jsonl` (séparés par `entrypoint`) |
| Codex | `~/.codex/sessions`, `~/.codex/archived_sessions` (`*.jsonl`, `*.jsonl.zst`) |
| Antigravity (agent, CLI, IDE) | `~/.gemini/antigravity[-cli\|-ide]/conversations/*.db` (protobuf, doublons fusionnés par id de réponse) |

### Limites d'abonnement

Les limites du forfait ChatGPT (lues via Codex) sont affichées sous **ChatGPT** ; l'usage reste sous **Codex**.

Les quotas sont interrogés en direct au plus toutes les 5 min par fournisseur via `limits_cache.json` (backoff 10 puis 20 min en cas d'erreur, respect de `Retry-After` sur `429` ; le bouton *Actualiser* réessaie après 30 s sur les erreurs hors `429`). Chaque jeton n'est envoyé qu'à son fournisseur. Lorsque l'`accessToken` Claude (8 h) expire, `_claude_refresh` échange automatiquement le `refreshToken` auprès de l'endpoint OAuth Anthropic et réécrit atomiquement les jetons renouvelés dans `~/.claude/.credentials.json` afin que le CLI reste connecté.

| Client | Jeton | Endpoint |
|--------|-------|----------|
| Claude | `~/.claude/.credentials.json` | `api.anthropic.com/api/oauth/usage` |
| ChatGPT (Codex) | `~/.codex/auth.json` | `chatgpt.com/backend-api/wham/usage` |
| Antigravity | `~/.gemini/antigravity/daemon/hub_*.json` | `127.0.0.1:<port>` `LanguageServerService/RetrieveUserQuotaSummary` |

- **Antigravity** : lu depuis son serveur local (`127.0.0.1`, sans proxy) tant que l'application tourne, avec repli automatique sur `agy usage --json` (y compris via le `usage-home` de T3 Code sous `~/.t3/userdata/providers/antigravity/*/usage-home`) quand Antigravity Desktop est fermé ; découpe par groupe de modèles (`Antigravity · Gemini`, `Antigravity · Claude/GPT`). Si ni le serveur local ni `agy` ne répondent, le dernier relevé reste affiché avec *« Antigravity fermé »*.
- **En cas d'erreur** (`connexion expirée`, `trop de requêtes`…) : le dernier relevé live (ou snapshot local Codex) reste affiché, marqué `*` dans l'infobulle et *« relevé il y a … »* dans le panneau.

## Performances & tarification

- Lecture de tout l'historique (~8 500 réponses) : **0,13 s** avec le lecteur Rust et son cache (~0,9 s à froid), contre ~3 s en Python (`test_tray.py` vérifie l'égalité stricte entre les deux).
- **Économies du cache** (`saved`) : coût du même prompt facturé entièrement en entrée fraîche (y compris lectures et écritures de cache) moins le coût réel.
- Tarifs issus de LiteLLM (paliers long-context inclus, `MODEL_ALIASES` pour les modèles sans entrée dédiée), cohérents à ±0,5 % avec `tokscale --json`.
