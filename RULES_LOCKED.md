# Règles de prédiction du football réel

## Sources et périmètre

- Analyser uniquement les matchs de football réel reçus par le collecteur 1xBet.
- Respecter les identifiants de championnats configurés pour la collecte.
- Ne pas utiliser de données, règles ou statistiques de football virtuel.

## Marchés

- Utiliser les marchés standards réellement présents dans le flux, comme 1X2,
  double chance, totaux de buts, totaux par équipe et BTTS.
- Ignorer les marchés de tirs au but, de mort subite et tout marché propre aux
  matchs virtuels.
- Ne pas déduire le sens d'un marché à partir de son seul identifiant numérique;
  confirmer son libellé et ses issues avant de le régler.
- Transmettre le signal `model_ou.joblib` aux analyses football de Terminat-AI,
  Ollama et aux analyses générées, y compris lors de l'évaluation de marchés
  différents de Total.
- Le modèle reste entraîné pour la cible Over/Under 2,5 : sa probabilité est
  directe uniquement pour cette cible. Pour les autres marchés, l'utiliser
  comme contexte de buts et de cohérence, jamais comme probabilité de victoire,
  BTTS ou handicap.

## Règlement des paris football

- Sauf marché explicitement distinct, le résultat football est celui des
  90 minutes et arrêts de jeu. Les prolongations et tirs au but sont exclus.
  « Se qualifier » et « vainqueur de la coupe » sont des marchés séparés qui
  peuvent inclure ces périodes; ne pas les confondre avec le 1X2.
- 1X2 : victoire domicile, nul ou victoire extérieur à la fin du temps
  réglementaire. Double chance : 1X (domicile ou nul), X2/2X (extérieur ou nul),
  12 (l'une des équipes gagne). Remboursé si nul : victoire de l'équipe choisie,
  mise remboursée en cas de nul.
- Handicap à trois issues : appliquer le handicap au score, puis régler l'issue
  domicile/nul/extérieur; sur une ligne entière, le nul handicap correspond à
  l'égalité après ajustement. Handicap à deux issues : un résultat exactement
  égal à la ligne est remboursé lorsque le marché est une ligne entière.
- Plus/Moins de X,5 buts : régler sur le total des buts du temps réglementaire;
  Plus de 2,5 exige au moins 3 buts et Moins de 2,5 au plus 2. BTTS Oui exige un
  but de chaque équipe; Non signifie qu'au moins une équipe ne marque pas. Un
  but contre son camp compte pour l'équipe créditée du but.
- Score exact : score final du temps réglementaire. Score de mi-temps : score à
  la fin de la première période, et ne régler qu'une fois cette période terminée.
- Cartons : le barème (jaune, rouge, plafond par joueur et exclusion des cartons
  après le coup de sifflet final) dépend de l'opérateur. Buteur : temps
  réglementaire, joueur absent annulé et but contre son camp ignoré. Ces marchés
  restent exclus tant que le flux ne fournit pas les événements et le barème
  nécessaires.

## Incidents et données de règlement

- Report/annulation : la règle des 48 heures mentionnée par l'ANJ ne s'applique
  pas automatiquement à tous les opérateurs. Il faut connaître l'opérateur,
  l'heure initialement prévue et la nouvelle heure; sans ces données, ne pas
  régler automatiquement le ticket.
- Match abandonné : appliquer le règlement de l'opérateur (annulation, sauf
  marché déjà acquis ou reprise le même jour local lorsque cette règle s'applique).
  Sans statut d'abandon officiel et règle opérateur configurée, garder le ticket
  non réglé plutôt que d'inventer un résultat.
- VAR : utiliser uniquement le résultat final confirmé par la source. Une
  correction après règlement exige une mise à jour officielle; les données
  actuelles ne permettent pas d'identifier les tickets placés entre l'événement
  et la décision VAR.
- Match amical : utiliser le résultat final réel fourni par la source, même si
  la durée jouée diffère de 90 minutes.
- Les marchés de prolongation sont annulés si aucune prolongation n'a lieu.
  Les formats inhabituels et les marchés de mi-temps suivent le règlement de
  l'opérateur.
- Handicap européen à trois issues et remboursé si nul ne doivent pas être
  proposés tant que leurs trois issues / règles et leurs identifiants de marché
  ne sont pas explicitement reconnus dans le flux. Ne pas les assimiler à un
  handicap asiatique.

## Qualité des prédictions

- Comparer les marchés admissibles sans bonus fixe en faveur du 1X2 ou des
  totaux. Conserver les familles de marchés réellement fournies et réglables
  (handicap, double chance, BTTS, totaux par équipe, pair/impair, sans encaisser,
  etc.) dans la sélection; diversifier les propositions par famille, sans
  forcer un pari lorsqu'aucun ne satisfait les critères de validation.
- Ne pas présenter une cote brute ni une estimation de démarrage à froid comme
  un pari IA validé.
- En l'absence d'historique suffisant de football réel, s'abstenir de valider
  un pari et signaler clairement le manque de données.
- Les colonnes historiques conservées dans la base pour compatibilité ne
  doivent pas participer aux prédictions de football réel.
