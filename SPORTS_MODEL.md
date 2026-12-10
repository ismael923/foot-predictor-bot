# Modèle sportif de production

Le modèle `sports_prediction_model.joblib` est entraîné depuis
`football_history.db` pour prédire les trois issues 1X2 :
domicile, nul et extérieur.

## Entraînement

```powershell
python -c "from pathlib import Path; from sports_prediction_model import train_sports_prediction_model; print(train_sports_prediction_model(db_path=Path('football_history.db'), model_path=Path('artifacts/sports_prediction_model.joblib')))"`
```

La validation est chronologique. Les artefacts sont remplacés atomiquement
après l'entraînement :

- `artifacts/sports_prediction_model.joblib`
- `artifacts/sports_prediction_model.json`

## API locale

```powershell
python sports_prediction_api.py
```

Endpoints :

- `GET /health`
- `POST /predict`
- `POST /train`

Exemple :

```json
{
  "game_id": "123",
  "start_ts": 1797000000,
  "home_team": "Toulouse",
  "away_team": "Stade Rennais"
}
```

Le bot charge directement l'artefact et réentraîne automatiquement toutes les
heures. Ollama reste l'unique décideur du ticket; le modèle sportif fournit
uniquement ses probabilités 1X2 au contexte d'arbitrage.

## PostgreSQL

Le schéma [`postgres/schema.sql`](postgres/schema.sql) permet de stocker les
matchs, les artefacts promus et les prédictions. L'exécution locale utilise
SQLite afin de rester autonome; PostgreSQL devient le stockage recommandé
lorsqu'un serveur partagé ou une infrastructure distribuée est disponible.
