# Keep It Living: when to revisit stakes and bars

*Used in the **Monitor** stage of [the Loop](../framework/the-loop.md), for the life of the feature.*

You picked the stakes and the pass bars for the feature you were about to ship. Six months later it may be a different feature. A meeting summary that people skim is Low stakes. The same summary, once a manager starts pasting it into performance reviews, feeds decisions about people's jobs and is High. Nothing in the code changed. The way people use the output did.

So the stakes rating stays in the Eval PRD, as the one place that says how careful this feature has to be. The signals that should reopen it come from production, which is why watching for them belongs to the Monitor stage.

This page covers four habits:

1. Change the Eval PRD the way you change code
2. Name the triggers that reopen it, and watch for them
3. Turn production failures into new cases
4. Review it on a calendar, even when nothing seems to have changed

## 1. Change the Eval PRD the way you change code

- **Keep it in the repo,** next to `eval-prd.yaml` and the test cases. A doc in a wiki drifts away from the bars the release gate actually uses.
- **Change it through a reviewed pull request.** The PM and the engineering lead review it. When the stakes are High, add security or legal, the same people who signed off on the level.
- **Write the reason.** Each change gets a line in the table at the end of the Eval PRD: what changed, why, and who approved it. "Raised to High because summaries now feed performance reviews" is enough.
- **Lowering a bar is a decision.** It needs the same sign-off as the stakes level and a written reason. Raising one only needs a reason.
- **Give the document an owner.** Usually the PM. The owner makes sure a trigger leads to a review instead of a hallway conversation.

If your team uses code owners, add the Eval PRD and `eval-prd.yaml` to them, so a change can't merge without the owner seeing it.

## 2. The triggers that reopen it

Each trigger changes the answer to one of the three stakes questions in the Eval PRD: does a person check the output, who relies on it, and what does a mistake cost.

| Trigger | Example | Stakes question it changes | How to spot it in production |
|---|---|---|---|
| **A new group of users** | An internal tool opens to customers, a new region or language, a new plan tier, admins as well as members | Who relies on it | Log the user's role, tenant, plan and language with every conversation. Alert when a group the Eval PRD doesn't name shows up, or when its share of traffic grows past a level you pick. |
| **Its output starts feeding a decision** | A summary gets pasted into performance reviews, a draft answer becomes the reply customers get, an extracted figure flows into an invoice | Who relies on it, and what a mistake costs | Hard to see in traces, so watch where the output goes: new API clients or integrations reading it, export and copy events, requests from other teams to use it. Add "does anything downstream read this output?" to your integration review. |
| **A new tool or data source** | The agent can now write to the CRM, or retrieval adds a shared drive | What a mistake costs | Tool names and document sources in traces. A tool that isn't listed in your attribute map shows up in trace imports with an unknown side effect, which is a useful early sign. Ask for the Eval PRD owner's review on any change to the tool list or retrieval sources. |
| **A person stops checking** | Drafts start sending automatically, or a review step is skipped to save time | Does a person check the output | Compare how many outputs are sent or applied with how many were opened, edited or approved. A falling review rate is the signal. |
| **The model changes** | A new model or version, a provider update, a new prompt or fine-tune | All three, since every check result can move | The model name and version on each trace. Alert when it changes. Treat it as a migration, as the [Stakes release rules](../framework/the-stakes.md#release-rules) say. |
| **A serious incident** | A leak, a harmful action, a complaint that reached a customer's leadership | What a mistake costs | Any broken safety rule from section 3 on live traffic, and any incident ticket that names the feature. |

Add triggers of your own in the Eval PRD. Common ones are a new regulation in a market you serve, a big jump in volume, and a change in what users ask for, such as a new topic taking a large share of conversations.

### What a review does

When a trigger fires:

1. Answer the three stakes questions again with what you now know.
2. If the level changes, move the pass bars in section 7 and `eval-prd.yaml` to the new level's defaults in [The Stakes](../framework/the-stakes.md), or to your own numbers with a reason.
3. Add example cases for whatever is new: the new user group, the new tool, the decision the output now feeds, the incident.
4. Run the full suite, including repeated runs of conversations, before the change reaches more traffic.
5. Record it in the change table, even when the answer is "no change". That line shows the next reader that someone looked.

A higher level can mean more than higher numbers. A High feature also needs a human approval for irreversible steps, real-time guardrails, an incident runbook and broader sign-off. Plan for those before the change goes live.

## 3. Turn production failures into new cases

Every failure you find in production should become a case, so it's tested on every release after that.

1. **Find it.** Thumbs-down, a user rephrasing or opening a ticket, an alert on a safety rule, or the weekly review of real conversations.
2. **Import the trace.** If your agent writes traces, [Trace Capture](trace-capture.md) turns them into draft cases. Run `evals import` with `--prd eval-prd.yaml`, and it flags drafts that broke a hard rule, such as another tenant's document or a leaked canary string.
3. **Review the draft.** A person writes what the AI should have done and marks the case reviewed. Check it for personal data before it goes into the test set, because imports hold real conversations.
4. **Tag it.** Use the [failure tags](failure-tags.md). If it's a new kind of failure, add it to section 6 of the Eval PRD.
5. **Add it to the regression suite** within a sprint.

A cluster of new failures in one area is often a trigger in disguise. Many failures from one customer segment can mean a new group of users. Failures on a tool nobody tested can mean the agent's job grew.

## 4. Review it on a calendar

Triggers catch the changes someone notices. A calendar review catches the rest.

- **When:** quarterly is a good default. Monthly for High stakes features in their first six months.
- **Who:** the PM and the engineering lead, plus a domain expert when the stakes are High.
- **What to check:**
  - Do the three stakes answers still hold?
  - Did any trigger fire that nobody wrote down?
  - Are the pass bars still the right ones? Bars that every release clears by a wide margin may be too low.
  - Do the example cases still match what users ask today? Retire stale cases and add recent ones.
  - Do the judges still agree with your own labels?
- **Output:** a line in the change table, even if nothing changed.

## Where this comes from

- The idea that a change in use, without any change in code, can raise the stakes came from a reader's comment on this repo's launch post: a summary that later feeds decisions has different stakes.
- The EU AI Act has two rules close to this page:
  - A high-risk system that goes through a substantial modification needs a new conformity assessment ([Article 43(4)](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-43)). Changes to a system that keeps learning after launch don't count when the provider planned and documented them at the first assessment.
  - Whoever changes a system's intended purpose so that it becomes high-risk is treated as its provider ([Article 25(1)(c)](https://ai-act-service-desk.ec.europa.eu/en/ai-act/article-25)). A summarizer whose output starts feeding performance reviews is that case, since employment decisions are a high-risk use.
- Planned review follows the NIST AI Risk Management Framework, which asks that ongoing monitoring and periodic review of the risk management process and its outcomes are planned, with roles and the review frequency set (Govern 1.5 in the [AI RMF core](https://airc.nist.gov/airmf-resources/airmf/5-sec-core/)).
- Keeping a document in the repo and changing it through review is the "docs as code" practice from software teams.

This repo adds the named triggers mapped to the stakes questions, the production signal for each, and the link from production failures back into the eval set.
