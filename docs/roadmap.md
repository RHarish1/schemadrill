# What's next

Only what isn't done. What is done is in the [changelog](changelog.md).

## Now: better answers

1. **Get a real starting score.** The [BIRD run](../evaluation/bird/README.md) is ready. The score is pending.
2. **Sort the wrong answers by cause,** to see what to fix first.
3. **Find the right tables more often.** With 6 tables per question, the search finds all needed ones for 424 of BIRD's 500
   questions, so about 85% is the ceiling. Showing 10, or adding tables linked by a foreign key, gives 496. Sending small
   databases whole gives 500.
4. **Then a tougher benchmark,** and improve on that.

## Now: how much can it take?

A load test on one CPU core, like the live server, with a stand-in for Gemini. Questions per second, the median, the slowest
1%, and what gives way first.

## Soon

- **Keep the model's SQL out of the logs when it can't be parsed.** Today a piece of it is logged, even for a user's own database.
- **Test every connection endpoint with a second user,** on a real Postgres.
- **Create tables in a migration step,** not when the app first needs them. Then the app can run as a role that owns nothing.
- **Load the demo data into the search automatically,** and remove tables that no longer exist.
- **Renew an expired connection.** Listing your connections deletes expired ones, so re-ingesting one after that fails with a 404.
- **Notice changed tables.** Today you only get a hint after a query fails, and re-ingest by hand.
- **Pass `/api` on in the frontend's development server.**
- **Link the [Neon guide](wiki/connect-neon.md) from the app,** and where to get a free account.

## Later

- **Other model providers.** [`LLMProvider`](../app/providers/base.py) is there, and only Gemini is built. The page and some messages
  still name Gemini.
- **Edit the SQL** and run it again, through the same guard.
- **Search the finished logs for credentials** with an outside tool, as a second check. Worth its cost once people pay for this.
- **Question history,** and how much of your quota you've used.
- **Upload a CSV or Excel file.** This would be the first feature that writes to a user's database, so it needs rules first:
  - The model never writes. You upload, look at a preview and confirm.
  - It uses a second connection string that can write, never the one for questions.
  - New tables only at first, with cleaned and quoted names, loaded in one transaction.
