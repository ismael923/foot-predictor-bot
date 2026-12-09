# Configuration sécurisée

Le déploiement lit les secrets dans Azure Key Vault via l’identité managée de
l’application. Ne mettez aucune valeur secrète dans Bicep, les paramètres de
déploiement, le dépôt ou les journaux. Le fichier `.env` local n’est ni requis
ni consulté par l’infrastructure.

Créez ces huit secrets dans le coffre nommé par `keyVaultName` avant d’activer
l’image de l’application :

| Variable d’environnement | Nom du secret Key Vault |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | `telegram-bot-token` |
| `TELEGRAM_CHAT_ID` | `telegram-chat-id` |
| `GROQ_API_KEY` | `groq-api-key` |
| `DASHBOARD_USERNAME` | `dashboard-username` |
| `DASHBOARD_PASSWORD` | `dashboard-password` |
| `API_FOOTBALL_KEY` | `api-football-key` |
| `API_KEY` | `api-key` |
| `API_BEARER_TOKEN` | `api-bearer-token` |

`GROQ_MODEL` est le neuvième paramètre applicatif, mais ce n’est pas un secret :
il est défini directement dans la configuration du Container App.

Dans le portail Azure, ouvrez Key Vault > Secrets > Generate/Import et créez
chaque entrée avec sa valeur fournie par le service concerné. N’utilisez pas de
valeurs vides ou fictives. Les intégrations sans identifiants valides ne
fonctionneront pas.
