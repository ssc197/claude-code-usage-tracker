# Contributing

Thanks for contributing.

## Development

Run the tests with:

```bash
python -m unittest discover -s tests -v
```

## Privacy

Do not commit real Claude Code transcripts, prompts, source code, API keys, credentials, or customer data.

Use synthetic/anonymized fixtures under `tests/fixtures/`.

## Compatibility

When changing transcript parsing:

1. Keep unknown fields optional.
2. Avoid depending on a single Claude Code version-specific field.
3. Deduplicate repeated assistant records (same `message.id`, one record per content block).
4. Add a synthetic fixture covering the new behavior.
5. Never silently report missing usage as zero-cost billing. Set `transcript_available: false` instead.
6. Treat subagent usage as part of the totals, not as an addition to them. Sidechain turns
   are identified by `isSidechain` in the main transcript.
7. Compare timestamps as instants, not strings — transcripts can carry non-UTC offsets.
8. Keep the `SessionEnd` path idempotent: the hook can fire twice for one session, and the
   later record must win without discarding a previously captured cost.
9. Keep the status-line path cheap. It runs on every render; do not add work or writes there.
10. Do not attribute token cost to an individual skill invocation. A `Skill` tool call marks
    where its instructions were loaded, not where its effect on the conversation ends, so any
    such number would look precise while being made up. `skills_invoked` records name, count
    and first-seen timestamp only — keep it that way.
11. Subagent type comes from `attributionAgent` on subagent assistant records; it is absent on
    some Claude Code versions, so treat `unknown` as "not reported," not "no agent ran."

Verified against Claude Code 2.1.267 transcripts.
