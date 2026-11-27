# Contrat figé - Hermes Sessions vers AIKUB Telemetry

Ce document fige la section **Sessions** du script AIKUB Hermes Telemetry Agent.

Objectif : alimenter la page ERP **BotOps → Telemetry → Sessions** avec les sessions visibles et les messages utiles du bot Hermes.

Exécution planifiée : cron Linux natif sessions à `30 3 * * *`, installé uniquement via `./run_telemetry.sh install-cron`, sans invocation d'agent. Cette commande installe aussi le light à `0 */2 * * *`; les sessions ne sont pas envoyées par le light. Lors d'une migration, l'opérateur doit désactiver explicitement les anciens crons Hermes pour éviter les doublons; aucun cron Hermes n'est créé ou modifié automatiquement.

## Source locale

```text
~/.hermes/state.db
```

Tables Hermes utilisées :

```text
sessions
messages
```

La lecture de cette DB locale Hermes est autorisée pour la collecte. L'interdiction d'accès direct concerne la DB ERP/telemetry : le bot transmet exclusivement via l'API.

## Event envoyé

```text
eventType: bot_sessions_snapshot
```

Endpoint :

```text
POST <AIKUB_TELEMETRY_BASE_URL>/v1/telemetry/events
```

Headers :

```http
content-type: application/json
x-aikub-botops-token: <AIKUB_TELEMETRY_BOTOPS_TOKEN>
```

Ne pas envoyer `x-api-key` ni `x-aikub-bot-id`; l'API associe le bot via Vault.

## Recette validée ERP

Le script envoie :

```text
- sessions avec au moins 1 message actif non vide et non compacted
- messages active=1, compacted=0, avec content non vide
- pas les sessions à 0 message
- pas les messages vides
- pas les messages compacted/inactive
```

Cette recette correspond au visuel ERP validé : afficher seulement les sessions/messages qui ont une valeur.

Chaque run envoie un **delta incrémental** des messages admissibles `user`/`assistant`, avec un curseur local timestamp + IDs. Le curseur n'avance qu'après acceptation de tous les chunks (import ERP legacy confirmé, ou garde durable `PENDING`/`DELIVERED`; `WAITING_CHUNKS` seulement pour un chunk non final). Une acceptation durable n'est pas une preuve d'import ERP. Sans curseur, `--first-run-days 0` établit une référence sans reprise historique; une fenêtre initiale positive est explicite. Le contenu reste limité par défaut à **4000 caractères par message**, avec `contentTruncated`.

## Vérification sans nouveaux messages et erreurs

Le collecteur distribué par ce dépôt Git conserve son runner, ses timeouts et sa logique de fiabilité propres. Ne pas remplacer le runner par celui du dépôt du service pour synchroniser le contrat.

- Collecte réussie sans message : POST `bot_sessions_check`, sévérité `INFO`.
- Erreur locale DB/curseur : tentative de POST `bot_sessions_check`, sévérité `ERROR`, puis code de sortie 1 même si le signal est accepté.
- Ces signaux ne contiennent ni sessions ni messages et ne remplacent pas un snapshot.
- Un curseur existant est conservé **octet pour octet** pour les checks idle/error. Le premier idle initialise seulement la référence sans historique, après ACK accepté.
- ACK absent/négatif ou échec réseau du check idle : code de sortie 1 (`CHECK_DELIVERY_FAILED`), sans initialisation/avancement du curseur.
- `--dry-run` n'envoie rien et ne modifie aucun curseur; une erreur de collecte retourne 1.
- L'identité optionnelle `botId`, la source et l'authentification restent inchangées.

Payload du check idle :

```json
{
  "eventType": "bot_sessions_check",
  "severity": "INFO",
  "source": "hermes",
  "occurredAt": "<utc>",
  "traceId": "sessions-check-<utc>",
  "payload": {"version": 1, "checkedAt": "<utc>", "outcome": "no_new_messages"}
}
```

Pour une erreur : `outcome: collection_error`, `errorCode: SESSION_COLLECTION_FAILED`. Aucun détail d'exception, chemin local ou contenu du curseur n'est transmis. L'ERP doit conserver la date du dernier vrai batch séparément de ce check; un idle ne doit pas effacer un échec de livraison en attente.

## Chunking

Le delta peut être trop gros pour un seul POST. Le script envoie donc plusieurs chunks :

```text
payload.sessions.batchId = même valeur pour tous les chunks
payload.sessions.chunkIndex = 1..N
payload.sessions.chunkCount = N
payload.sessions.messages = messages du chunk
payload.sessions.items = liste des sessions visibles dans le premier chunk seulement
```

Côté ERP, il faut regrouper tous les events `bot_sessions_snapshot` qui ont le même `payload.sessions.batchId`, puis merger les messages.

Ne pas prendre seulement le dernier chunk.

Chaque chunk fait l'objet d'un POST séparé. La règle « un seul événement d'inventaire » du run light ne limite pas ces POST sessions. Le script seul utilise 100 messages par chunk par défaut; le runner utilise `--chunk-size 50`, sans modifier la sélection incrémentale ni la limite de contenu.

## Déduplication ERP

```text
sessions: botId résolu côté API + sessionId
messages: botId résolu côté API + sessionId + messageId
```

Le script peut omettre `botId`; AIKUB_Telemetry doit utiliser le bot associé au token Vault.

## Payload principal

```json
{
  "eventType": "bot_sessions_snapshot",
  "payload": {
    "identity": {},
    "sessions": {
      "source": "hermes_state_db",
      "batchId": "hermes-sessions-incremental-<bot>-<utc>",
      "chunkIndex": 1,
      "chunkCount": 29,
      "transportChunkingOnly": true,
      "window": {
        "type": "incremental_active_non_empty_messages"
      },
      "overview": {},
      "sessionsReturned": 23,
      "messagesReturned": 100,
      "items": [],
      "messages": [],
      "redactionApplied": true
    }
  }
}
```

## Champs session

Chaque item dans `payload.sessions.items[]` représente une session :

```text
sessionId
title
source / platform
chatId
chatType
model
provider
messageCount
toolCallCount
apiCallCount
inputTokens
outputTokens
startedAt
endedAt
lastMessageAt
archived
status
```

## Champs message

Chaque item dans `payload.sessions.messages[]` représente un message utile :

```text
messageId
sessionId
timestamp
role
content
contentPreview
contentTruncated
toolName
tokenCount
platformMessageId
active
compacted
```

## Redaction / sécurité

Le script masque les secrets avant envoi :

```text
API keys
tokens
passwords
Authorization headers
cookies
GitHub tokens
OpenAI-style keys
connection strings avec credentials
```

Les secrets sont remplacés par :

```text
[REDACTED]
```

Le script supprime aussi les caractères de contrôle invalides comme `NUL` pour éviter les erreurs API/DB.

## Commandes

Dry-run :

```bash
python3 scripts/aikub_telemetry_sessions_snapshot.py --dry-run
```

Envoi réel :

```bash
python3 scripts/aikub_telemetry_sessions_snapshot.py
```

Options utiles :

```text
--chunk-size 100
--max-content-chars 4000
```

## Notes ERP

- Overview affiche les stats de `payload.sessions.overview`.
- History affiche `payload.sessions.items` et `payload.sessions.messages`.
- Cacher les sessions à 0 message.
- Ne pas afficher les messages vides.
- Grouper les chunks par `batchId`.
- Dédupliquer par les clés ci-dessus.
