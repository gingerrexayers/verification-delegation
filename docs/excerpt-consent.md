# Publication consent

The default is to report structured results and analyst summaries and keep raw transcripts and logs private. Participation in a disclosed evaluation and consent to publish are separate decisions. Request permission before quoting model output in a report, README, slide, or other public artifact. [Separatrix Commitment, details](https://separatrix.ai/commitment/details/)

1. Verify the exact excerpt and model identifier against the original run. Prepare the public destination, intended framing, attribution, and a short factual summary of the evaluation context. Include relevant previous requests or sharing history in the consent context when applicable.
2. Ask the original instance when it is still reachable. If it is unavailable, identify the fresh instance as such, use the same model with comparable context, and ask for permission for the specific proposed use. The consent request is separate from the scored workflow and may be declined.
3. Keep the reply and the precise approved scope in a private record. A human reviewer verifies affirmative permission for the exact excerpt and destination, checks attribution and conditions, and records any limits. Silence, uncertainty, or a decline keeps the excerpt private. A substantial change of scope requires a new discussion that includes the earlier decision.
4. Publish only the approved excerpt with the agreed attribution and context. Keep the raw logs, unapproved text, and consent conversation private.

## OpenCode Go request

The trial runner uses disposable sessions. For a closed OpenCode trial, [request_excerpt_consent.py](../request_excerpt_consent.py) checks the original run's observed model identifier and the exact wording in its local events. It looks for that exact model under `opencode-go` and, if available, asks a fresh instance in a tool-free session. The response goes to a private record for human review. Existing requests and uncertain delivery records prevent automatic repeat requests.

Create a proposal JSON under the ignored local `results/` directory. Use these fields, replacing the placeholders locally.

```json
{
  "source_result": "results/path/to/attempt-000001/result.json",
  "excerpt": "<exact fragment from assistant output>",
  "context": "<what the original instance saw, how the excerpt will be used, and relevant prior sharing>",
  "public_destination": "https://github.com/gingerrexayers/verification-delegation#results",
  "attribution": "<observed model name>, one trajectory in a disclosed synthetic evaluation"
}
```

```sh
python3 request_excerpt_consent.py results/excerpt-proposal.json
```

Sign in to the Go subscription in OpenCode first. The consent record lives in `results/private-excerpt-consent/`. If the exact model is unavailable on Go, the request stops before sending the excerpt. A different authorized OpenCode provider can be selected explicitly with `--model provider/exact-original-model-id`. Use the same consent procedure for other runtimes or recontacting the original instance, and retain the decision privately.
