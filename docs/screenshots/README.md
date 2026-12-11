# Screenshots

Referenced from the top-level README. Retake them with the stack running and
the demos seeded against a real model — `mock:echo` renders as
`[mock:echo] <prompt>`, which shows the pipeline working but reads as filler.

```bash
make seed SEED_MODEL=gemini:gemini-flash-lite-latest USER_ID=<your-uuid>
make token USER_ID=<your-uuid>
make web
```

Then run each demo once from the UI so the traces have real content.

| file | page | what should be in frame |
|---|---|---|
| `canvas.png` | a workflow detail page | the graph plus the inspector panel with a node selected |
| `trace.png` | a run page | the coloured graph, the totals line, and one step expanded to show its output |
| `router.png` | a routed run page | both branches visible, one SUCCESS and one SKIPPED |

Keep them under ~400 KB each. A browser window around 1400px wide renders the
canvas and inspector side by side; narrower than 800px and the layout stacks.
