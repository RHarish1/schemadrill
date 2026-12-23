# Wiki: Use Your Own Gemini API Key (BYOK)

> Only **Google Gemini** is supported today. Other providers are planned (see
> [roadmap](../roadmap.md)). Provider consoles and model names change often.

Without a key, you use SchemaDrill's free tier, which has low request limits. With your own
key, you use your own Gemini quota, can choose a model, and can query your own Neon database.
Requests made with your key count against **your** Google account.

## Add a key

1. Create an API key in Google AI Studio (billing may be required for some models).
2. In SchemaDrill, click the tier badge (for example **Free tier**) to open
   **LLM API Key Settings**.
3. Paste the key and click **Validate**. SchemaDrill asks Google for the models your key can
   use. If Google is temporarily unavailable, SchemaDrill shows a built-in model list instead,
   and the key has **not** been verified at that point.
4. Choose a **Primary model** and, optionally, one **Fallback model**.

## Where your key goes

| Place | What happens |
| --- | --- |
| Your browser | The key is held in the page's memory only. It is not written to `sessionStorage`, `localStorage` or cookies |
| Your browser, preferences | The provider, chosen models and model list are saved in `sessionStorage`. They don't contain the key |
| Requests to SchemaDrill | Sent over HTTPS in the `X-LLM-Api-Key` header with each query and validation |
| SchemaDrill's server | Held in memory while handling requests, and used to call Gemini. It is **not saved** to a database or file |
| Model list cache | Kept in server memory for up to an hour, indexed by a keyed hash of your key, not the key itself |
| Logs | Your key is [filtered out](../safety.md#keeping-credentials-out-of-the-logs) of logs and error messages |

Because the server doesn't save your key, there is nothing to encrypt for storage and nothing
to delete from an account.

**You need to paste the key again after reloading or closing the page.** **Clear key**, signing
out, or Google rejecting the key also removes it from the page.

Any script running on the SchemaDrill page while your key is loaded could potentially access
it. Consider a separate key for SchemaDrill, set spending limits in your Google account, and
revoke the key in Google AI Studio when you no longer need it.

## Fallback model

If calls to the primary model keep failing with temporary errors (for example rate limits or
service errors), SchemaDrill can switch **once** to your fallback model for the rest of that
request. It uses the same key. It doesn't switch for an invalid key.

## Limits and errors

| Limit | Default |
| --- | --- |
| Queries with your key | 30 per minute |
| Key validations | 5 per minute |
| Calls to Gemini for one question | 12, including retries and the fallback model |
| Time for one question | 90 seconds |
| Free tier (no key) | 5 per hour and 15 per day per user, plus a limit shared by all users |

| Problem | What you see |
| --- | --- |
| Google rejects the key | A message to update your key; the page removes it |
| Your Gemini quota or rate limit is exceeded | A quota message. Wait, switch models, or check your Google quota |
| The chosen model isn't available to your key | A message to choose another. Validate the key again for a fresh list |
| Gemini is temporarily unavailable | A "busy or unavailable" message. Try again later |

SchemaDrill doesn't save multiple keys, rotate between keys, or retry a failed question for you
later.
