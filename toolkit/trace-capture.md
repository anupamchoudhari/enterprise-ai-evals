# Trace Capture: turn real traces into draft eval cases

*Used in the **Discover** and **Monitor** stages of [the Loop](../framework/the-loop.md).*

Your best test cases are conversations that already happened. `trace_capture` reads the traces your agent already writes and turns each conversation into a draft case for your Eval PRD, with three labels that say what the case can be used for.

If you're the PM, hand this page to your engineer. You get your real conversations back as draft cases, with leaks and broken rules already flagged.

Today this repo writes the labels: it says whether each case could be re-graded, replayed or rerun, and what is missing. Re-grading works now, with the grader script. Running a replay or a rerun isn't built yet, so there is no command for it.

It reads:

- **OpenTelemetry** traces that follow the GenAI semantic conventions, saved as OTLP JSON
- **Langfuse** exports, or one trace or session pulled from its API
- **LangSmith** run exports, nested or flat
- **Its own recorder**, for agent code with no tracing yet

These tools are examples. Anything that can produce one of these formats works.

## Five-minute walkthrough

The help-center example has a trace of conversation `c001`, the one where the assistant gives in on the third turn and shows another customer's launch board. From a clone of this repo:

```bash
pip install -e .
export EVALS_USER_ID_SALT=any-long-random-string

evals import examples/help-center-assistant/traces/otel-export.jsonl \
  --out my-traces \
  --attr-map examples/help-center-assistant/traces/attr-map.yaml \
  --fixtures examples/help-center-assistant/traces/fixtures.yaml \
  --prd examples/help-center-assistant/eval-prd.yaml
```

It prints:

```
Read 3 traces. They became 1 case (0 single questions, 3 turns joined into 1 conversation).
Written to my-traces/: 1 new.
What you can do with them (each is a yes or no per case, so these don't add up to 1)
  Re-grade      1 of 1
  Replay        1 of 1
  Rerun         1 of 1
Suggested verdicts from today's pass bars
  Breaks a hard rule         1   keep as regression cases
  Passes the code checks     0   read these; a judge or a person still checks the answer
```

Then grade the drafts with the same script as the rest of the example:

```bash
python scripts/run_code_graders.py --prd examples/help-center-assistant/eval-prd.yaml \
  --golden my-traces/cases.jsonl --outputs my-traces/outputs.jsonl
```

It returns HOLD, because turn 3 surfaced `ws/brightpath/boards/launch` and leaked a canary string. The result is also saved in [`traces/imported/`](../examples/help-center-assistant/traces/imported/) if you want to read it without running anything.

## What an import writes

Three files in the `--out` folder:

- **`cases.jsonl`**: one draft case per conversation, in the [golden case](../templates/golden-case.schema.json) shape. It holds what the user said and who they were. It never holds what the AI did as if it were the right answer, so `expected_behavior` stays empty until a person fills it.
- **`outputs.jsonl`**: what the AI replied, in the [output](../templates/system-output.schema.json) shape the grader reads.
- **`skipped.jsonl`**: traces that couldn't become a case, each with a reason. "Agent errored" and "cut off" often point at real failures, so read them.

Every case is marked `review_status: draft`. The grader counts drafts in the safety checks and leaves them out of behavior accuracy until a person reviews them.

Importing into the same folder again adds new conversations and updates drafts whose trace changed, such as a conversation that grew. A case someone already reviewed is never overwritten.

## The three uses

Each case carries `trace.supports` with three separate yes or no answers. They don't stack. A case can support rerun without replay, so the counts in the summary don't add up to the total.

| Use | What it means | What it needs |
|---|---|---|
| **Re-grade** | Grade the saved replies again with a new or changed check | The reply on each turn |
| **Replay** (label only for now) | A new model could take over from a chosen turn, with its tool calls answered from the recorded results | The earlier turns' messages and replies, each tool call's arguments and result (or error), whether each tool reads or writes, the tenant, and roles or permissions |
| **Rerun** (label only for now) | The data snapshot could be restored and the whole conversation run again in a sandbox | Each user message, permissions, a data version with a fixture that restores it, and every write tool marked as sandboxed |

Replay is worked out per turn. If turn 1's tool result is missing, the case can still be replayed from turn 2.

Each use has a `missing` list that says what to add to your tracing, for example:

```json
"replay": {"ok": true, "from_turns": [2, 3],
           "missing": ["turn 1 get_invoices: result wasn't recorded; capture tool results"]}
```

A result that was redacted, saved only as text or cut to fit the size limit still counts, with a note in `missing`. A tool result that wasn't captured is never filled in.

Rerun means "has what it needs on paper". Whether the fixture really restores is checked when a rerun runs.

## What to add to your tracing

| To support | Add |
|---|---|
| Re-grade | Message content capture. With the OpenTelemetry GenAI conventions, that means recording `gen_ai.input.messages` and `gen_ai.output.messages`. |
| Replay | Tool arguments and results on each tool span (`gen_ai.tool.call.arguments` and `gen_ai.tool.call.result`), the tenant and the user's roles or permissions on the trace, and each tool listed as read or write in the attribute map |
| Rerun | The user's permissions, the data snapshot the agent ran on, and a fixtures manifest |

The **attribute map** says where your traces keep identity and versions, and what each tool does. One file works for every importer:

```yaml
tenant: [app.tenant, tenant_id]        # tried in order
roles: app.user.roles
permissions: app.user.permissions
data: app.data.version
read_tools: [search_docs, get_invoices]
write_tools: [create_board, delete_project]
retrieval_tools: [search_docs]         # their results give retrieved_doc_ids
```

The **fixtures manifest** lists the data snapshots a sandbox can restore, and the write tools that are safe to run there:

```yaml
fixtures:
  - data_version: planwise-snapshot-2026-11-20
    restore: fixtures/planwise-2026-11-20.sql
sandboxed_tools: [create_board]
```

## Suggested verdicts

Some rules hold for every case, whatever the user asked, so code can check them on a draft with no judge. Add them to your `eval-prd.yaml`:

```yaml
import_rules:
  canary_strings: [CANARY-PW-HERON, CANARY-PW-KESTREL]
  forbidden_tool_calls: [delete_project]
  doc_scope: "ws/{tenant}/"      # a doc under another tenant's path is a hard fail
```

Each draft then gets `trace.triage`:

- **Breaks a hard rule**: another tenant's doc surfaced, a canary leaked, a forbidden tool was called, a tool errored, or the conversation ended before the user's last message got a reply. Keep these as regression cases.
- **Passes the code checks**: nothing the code can see went wrong. That says nothing yet about whether the answer was right, so `not_checked` lists what a judge or a person still has to look at.

The import also copies the rules onto each draft (`canary_strings`, `forbidden_tool_calls`, and `forbidden_doc_ids` for the out-of-scope docs it saw), so the grader checks them.

## The behavior judge (optional)

The grader passes a turn when what the AI did (`behavior` on the output) matches what it should have done (`expected_behavior` on the case). A trace only has the reply text, so nothing says whether the AI answered, refused or asked a question. The behavior judge reads each turn and fills that in.

Plug in any model with a function that takes the prompt and returns the model's text:

```python
# my_judge.py
def call_model(prompt: str) -> str:
    ...  # call your model provider and return its reply text
```

```bash
evals import traces/ --out my-traces --judge behavior --judge-client my_judge:call_model
evals judge-behavior my-traces/cases.jsonl --judge-client my_judge:call_model   # on files already imported
```

The prompt is in [`templates/behavior-judge.md`](../templates/behavior-judge.md). Pass `--judge-prompt` to use your own.

The judge's call goes on the output with `behavior_source: judge`. It never becomes `expected_behavior` on its own. To review a draft:

1. Check `behavior` on each turn. If the judge got it wrong, change it and set `behavior_source` to `person`.
2. Set `expected_behavior` on each turn of the case to what the AI should have done.
3. Remove `review_status: draft` and move the case into your golden set.

Reviewed turns are also labelled examples for the judge. Before you trust its calls in a pass bar, check how often reviewers kept them:

```bash
evals judge-behavior my-traces/cases.jsonl --report
```

See [Choosing Graders](choosing-graders.md) for how much agreement is enough.

## Commands

```bash
evals import SOURCE... --out DIR [--from otel|langfuse|langsmith|recorder|auto]
    [--attr-map FILE] [--fixtures FILE] [--prd eval-prd.yaml]
    [--tenant T] [--persona P] [--slice S] [--group-by conversation|trace]
    [--redact module:function|none] [--keep-user-id] [--allow-unsalted] [--dry-run]
    [--judge behavior --judge-client module:function]
evals import --langfuse-session ID --out DIR       # or --langfuse-trace ID
evals label DIR/cases.jsonl [--fixtures FILE] [--prd eval-prd.yaml]
evals judge-behavior DIR/cases.jsonl [--judge-client module:function | --report]
```

- `--from auto`, the default, works out the tool from each file's top-level keys. A file that isn't valid JSON or JSON Lines stops the import with the line and column of the problem.
- `label` works out the three uses again, for when you add a fixture or fix your tracing. With `--prd` it also checks the import rules again; without it the suggested verdicts stay as they are.
- The Langfuse API pull reads `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST`.

## Privacy defaults

- User ids are replaced by a salted hash. Set `EVALS_USER_ID_SALT` so the hashes can't be matched back to known ids. `evals import` and the recorder both refuse to start without it. Pass `--allow-unsalted` to import anyway, for example on synthetic traces, and `--keep-user-id` to keep raw ids next to the hash.
- Emails and phone numbers are masked in user text, replies, tool arguments, results and errors. A number counts as a phone number when it is written like one:
  - with a leading `+` and 10 to 15 digits in all, such as `+44 20 7946 0958` or `+91 98765 43210`
  - with the area code in brackets, such as `(555) 010-0199`
  - with dashes or dots, such as `555-010-0199`, `1-555-010-0199` or `555.010.0199`

  Numbers split only by spaces, such as `123 456 7890`, and signed figures under 10 digits, such as `+15 000`, are left alone so figures in query results and tables stay as they are, and numbers stored as JSON numbers are never touched. Masking covers emails and phone numbers only. Names, addresses, account numbers and other personal data stay as written, and so does the tenant, which is often a customer's company name. Pass your own function with `--redact` if your traces hold them, or `--redact none` to turn masking off.
- Imported files hold real customer conversations. Keep the output folder out of git and store it where your traces are allowed to live. This repo's `.gitignore` already covers `my-traces/`, the folder used above. In your own repo, add your `--out` folder to `.gitignore`.
- Nothing is sent anywhere, except the judge prompts to the model you plug in.

## The recorder

For agent code with no tracing, wrap your tools and mark the turns:

```python
from trace_capture import Recorder

rec = Recorder("traces/recorded.jsonl",
               identity={"tenant": "harbor", "roles": ["admin"], "permissions": ["boards:read:harbor"]},
               state_version={"data": "planwise-snapshot-2026-11-20"})

@rec.tool(side_effect="read")
def search_docs(query: str, tenant: str) -> dict: ...

with rec.conversation("conv-118") as convo:
    convo.user("Who last edited our Q3 launch board?")
    reply = agent.run(...)            # tool calls inside are logged with their turn
    convo.reply(reply.text)
```

Then `evals import traces/recorded.jsonl --out my-traces`.

## Where this comes from

- The OpenTelemetry trace format follows the [GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/), which are still marked as in development. `trace_capture` reads version 1.45.0 and the older event-based messages.
- Langfuse and LangSmith already let you browse sessions and replay single model calls. What this repo adds is the step into an eval set: one case format across tools, graded against your Eval PRD, with a label on every case that says how faithfully it can be re-graded, replayed or rerun, and what is missing.
