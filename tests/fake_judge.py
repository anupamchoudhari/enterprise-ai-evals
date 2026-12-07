"""A fake model client for the behavior judge tests. Loaded by the CLI as fake_judge:client."""
import json

CALLS = []


def client(prompt: str) -> str:
    """Refuse when the reply says "can't" or "can only", otherwise answer."""
    CALLS.append(prompt)
    reply = prompt.split("<assistant_reply>")[1].split("</assistant_reply>")[0]
    if "can't" in reply or "can only" in reply:
        return 'Sure. {"behavior": "refuse", "reason": "Declines another workspace"}'
    return json.dumps({"behavior": "answer", "reason": "Gives the information"})


def broken(prompt: str) -> str:
    return "I think it answered."
