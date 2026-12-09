# 🤖 PJDATAPLUS – Enterprise Data & AI Advisor

PJDATAPLUS is an AI agent built in **Azure AI Foundry** (gpt-5-mini) that answers questions
about Sage Pilot and gives practical data, analytics, and Azure advice to both technical and
business users.

It is grounded in the knowledge files in this folder: for anything about Sage Pilot it searches
these files first and is instructed to be honest about which features are complete, partial, or
not yet available.

## Files

| File | Purpose |
|---|---|
| [`00-instructions.md`](00-instructions.md) | The agent's system instructions (pasted into Azure AI Foundry) |
| [`01-sage-pilot-overview.md`](01-sage-pilot-overview.md) | What Sage Pilot does, workspace areas, exports, privacy |
| [`02-sage-capability-status.md`](02-sage-capability-status.md) | Audited status of every capability (fully built / partial / not available) |
| [`03-sage-database-schemas.md`](03-sage-database-schemas.md) | Database schemas the agent may write SQL against |
| [`04-sage-azure-architecture.md`](04-sage-azure-architecture.md) | Current Azure deployment and recommended enterprise architecture |

## How it works

1. Create an agent in Azure AI Foundry and paste the text from `00-instructions.md` into **Instructions**.
2. Upload files `01`–`04` as the agent's **knowledge**.
3. Ask questions such as _"Which Sage features are production-ready?"_ or
   _"Write a query for average salary by department."_
