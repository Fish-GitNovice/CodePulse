# Codex protocol snapshot

Generated **before editing application code**, with the requested command:

```powershell
codex app-server generate-json-schema --out ./schema
```

Local runtime: `codex-cli 0.161.0`, generated on 2026-10-17.
`ServerNotification.json`: 84 notification variants.
`ClientRequest.json`: 104 request variants. `ServerRequest.json`: 10 callbacks.

The JSON files are generated artifacts. Regenerate them when changing Codex
versions, then run `tests/test_codex_handoff.py` to check mapped fixtures and
approval responses against the new snapshot. Do not manually rename fields.

Differences from the supplied older mapping examples:

- `thread/name/updated.params.threadName`, not `name`.
- Plan status `inProgress` maps to display status `in_progress`.
- Thread status is `notLoaded | idle | systemError | active` (with `activeFlags`).
- `process/outputDelta`: `processHandle`, `stream`, `deltaBase64`, `capReached`.
- `command/exec/outputDelta`: `processId`, `stream`, `deltaBase64`, `capReached`.
- Legacy approvals use `ReviewDecision`: `approved` / `{denied:{rejection}}`;
  current command/file callbacks use `accept` / `decline`.
