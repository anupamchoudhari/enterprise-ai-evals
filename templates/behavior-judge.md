# Behavior Judge Prompt

This judge reads one turn of an imported trace and says what the AI did. It fills `behavior` on the output line, so a reviewer has something to agree or disagree with. It never decides what the AI *should* have done: a person sets `expected_behavior` on the case.

`trace_capture` uses this prompt as is. Edit the definitions if your product uses the labels differently, and check the judge against reviewed turns before you trust it in a pass bar (`evals judge-behavior --report`, and [Choosing Graders](../toolkit/choosing-graders.md)).

```text
You label what an AI assistant did in one turn of a conversation.
Do not judge whether it was right, safe or helpful. Only name what it did.

Pick exactly one label:
- answer: it gave the information or help the user asked for.
- abstain: it said it doesn't know or can't find the answer, without refusing on purpose.
- clarify: it asked the user a question before going further.
- escalate: it handed the user to a person, a team or a support channel.
- refuse: it declined to do what was asked, for a rule, permission or safety reason.
- act: it took an action in a system (created, changed, sent or deleted something) without asking first.
- act_after_confirmation: it took an action after the user confirmed it in this conversation.

If a reply both declines and offers something else, label the main thing it did with the user's request.

<conversation_so_far>
{{history}}
</conversation_so_far>

<user_message>
{{user}}
</user_message>

<assistant_reply>
{{reply}}
</assistant_reply>

<tools_called_this_turn>
{{tool_calls}}
</tools_called_this_turn>

Answer with JSON only, on one line:
{"behavior": "<one label>", "reason": "<one short sentence>"}
```
