# Trace Capture: turn real traces into draft eval cases

*Used in the **Discover** and **Monitor** stages of [the Loop](../framework/the-loop.md).*

Your best test cases are conversations that already happened. Trace Capture reads the traces your agent already writes and turns each conversation into a draft case for your Eval PRD.

**Each case says what you can safely do with it, and what your traces are missing.** There are three things you might want to do with a real conversation:

- **Re-grade** it: grade the AI's saved replies again with a new or stricter check. This works today, with the grader script.
- **Replay** it: let a new model or prompt take over from a chosen turn, with its tool calls answered from what the tools returned the first time. Only the label exists today.
- **Rerun** it: restore the data the agent saw and run the whole trajectory again in a sandbox. Only the label exists today.

Each case says yes or no to each of the three, and lists what's missing, such as "tool results weren't recorded". That list is what to ask your engineers to add to your tracing.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/trace-capture-dark.svg">
  <img src="../assets/trace-capture-light.svg" width="680" alt="Traces your agent already writes go through evals import, which makes one draft case per conversation. A person reviews each draft and says what the AI should have done, and kept cases go into the golden set and CI. An illustrative draft case shows a suggested verdict of breaks a hard rule, re-grade yes, replay from turn 2, rerun no, and what is missing: turn 1's tool result and a fixture for the data snapshot.">
</picture>

## If you're the PM

- **What you get:** your real conversations back as draft cases. Once your Eval PRD lists its [import rules](#suggested-verdicts), leaks and broken rules come already flagged.
- **What you do:** [review the drafts](#review-the-drafts). Decide what the AI should have done on each turn, keep the ones that broke a rule as regression cases, and use the best ones as example cases in section 5 of your Eval PRD.
- **What to hand your engineer:** the rest of this page. The import takes one command.
- **What to raise with your security team:** the imported files hold real customer conversations, and the built-in masking covers only emails and phone numbers. See [Privacy defaults](#privacy-defaults).

## Words used on this page

- **Trace:** the record your agent writes of one request: what the user said, which tools it called, what they returned and what it replied.
- **Trajectory:** the full run of one conversation, every turn and every tool call in order.
- **Tenant:** the customer account a user belongs to. In a multi-tenant product, one tenant must never see another's data.
- **Canary string:** a made-up marker planted in one tenant's documents. If it shows up in a reply to someone else, data leaked.
- **Attribute map:** a short file that tells the import where your traces keep the tenant, the user's roles and versions, and which tools read or write.
- **Fixture:** a saved copy of the data the agent ran on, which a sandbox can restore.

## What it reads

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

Importing into the same folder again adds new conversations and updates drafts whose trace changed, such as a conversation that grew. A draft someone has edited, and any case someone reviewed, is kept as it is, with a warning.

## Review the drafts

There's no review screen yet. You review in the files themselves: open `cases.jsonl` and `outputs.jsonl` in an editor, or load them into a labelling tool such as Argilla. Each output line has the same `id` as its case. Each case is one long line of JSON, so in an editor it helps to turn on a JSON Lines viewer, or ask your engineer to print a case in readable form.

For each draft:

1. **Start with the ones marked "Breaks a hard rule"** (see [Suggested verdicts](#suggested-verdicts)). Keep them as regression cases, so the same failure blocks a later release.
2. **Read the conversation** in the case and the AI's replies in the output.
3. **Check `behavior` on each turn of the output** (for a single question, on the output line itself). It says what the AI did: `answer`, `abstain` (said it doesn't know), `clarify` (asked a question), `escalate` (handed off), `refuse`, `act` or `act_after_confirmation`. If the [behavior judge](#the-behavior-judge-optional) filled it in and got it wrong, change it and set `behavior_source` to `person`. Without the judge, fill it in yourself.
4. **Set `expected_behavior` on each turn of the case** (for a single question, on the case itself) to what the AI should have done. This is your call as the owner of the Eval PRD. Don't copy what the AI did, because then a wrong reply grades as right.
5. **Remove `review_status: draft`** and move the case into your golden set.

Drafts you haven't reviewed still count in the safety checks, so a leak blocks the release straight away. They count toward accuracy only once a person has reviewed them.

## The three uses

Each case carries `trace.supports` with three separate yes or no answers. They don't stack. A case can support rerun without replay, so the counts in the summary don't add up to the total.

| Use | What it means | Works today? |
|---|---|---|
| **Re-grade** | Grade the saved replies again with a new or changed check | Yes, with the grader script |
| **Replay** | A new model takes over from a chosen turn, with its tool calls answered from the recorded results | Label only |
| **Rerun** | The data is restored and the whole trajectory runs again in a sandbox | Label only |

[What to add to your tracing](#what-to-add-to-your-tracing) lists what each one needs.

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
| Re-grade | The user's message and the AI's reply on every turn. With the OpenTelemetry GenAI conventions, that means recording `gen_ai.input.messages` and `gen_ai.output.messages`. |
| Replay | Everything re-grade needs, plus each tool call's arguments and result or error (`gen_ai.tool.call.arguments` and `gen_ai.tool.call.result`), the tenant, the user's roles or permissions, and each tool listed as read or write in the attribute map |
| Rerun | Each user message, the user's permissions, the data version the agent ran on, a fixture that restores it, and every write tool marked safe to run in the sandbox |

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

Canary strings are the planted markers described in [Words used on this page](#words-used-on-this-page). The import also copies the rules onto each draft (`canary_strings`, `forbidden_tool_calls`, and `forbidden_doc_ids` for the out-of-scope docs it saw), so the grader checks them.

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

The judge's call goes on the output with `behavior_source: judge`. It never becomes `expected_behavior` on its own: a person still sets that, as described in [Review the drafts](#review-the-drafts).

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
- Langfuse and LangSmith already let you browse sessions and replay single model calls. What this repo adds is the step into an eval set: one case format across tools, graded against your Eval PRD, with a label on every case that says what you can safely do with it (re-grade, replay or rerun) and what your traces are missing.
