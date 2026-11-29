# Wiki: Connect Your Neon Database

> Neon's dashboard labels may change; if a button has moved, look for "Connect" or
> "Connection details" on your project page.

## What you are giving SchemaDrill

A Neon connection string looks like this:

```text
postgresql://USER:PASSWORD@ep-xxxx.region.aws.neon.tech/DBNAME?sslmode=require
```

It is **not** a share link like a Google Drive link. It is a **username and password** for a
database role. Anyone who has it has that role's access.

SchemaDrill only accepts a **read-only** role. It rejects the default owner role (often
`neondb_owner`) and roles that can write to your tables.

Querying your own database also requires your own Gemini API key (BYOK) by default.

## Where your data goes

| Data | Where it is kept |
| --- | --- |
| Connection string, including the password | In your browser tab's `sessionStorage`. SchemaDrill's database never stores it |
| The same string, while a request runs | Sent over HTTPS in the `X-DB-Url` header and held in server memory for that request |
| Connection label, hostname, database name, role name, schema names, status | SchemaDrill's database |
| Table definitions (table and column names, types and foreign keys) and their embeddings | SchemaDrill's database. **Table rows are not stored or embedded** |
| Your question and the definitions of the tables retrieved for it | Sent to Gemini. If a generated query fails, the retry also sends that SQL and the error message, which can quote values from the query or your data |
| Query results | Returned to your browser. They are not sent to Gemini or stored |

- The password is **not encrypted and saved for later**, because it is not saved on the server
  at all.
- In the browser, `sessionStorage` is not encrypted. Any script running on the SchemaDrill page
  could read it. Use a dedicated read-only role so that a leaked string has limited power.
- Signing out clears the stored connection strings. In a new tab or session, you may need to
  paste the string again (**Reconnect**).
- Server logs can include the database hostname and table names. SchemaDrill is designed to redact connection
  strings and passwords from logs.

## Step 1: Create a read-only role

Run this once in the Neon SQL Editor. Replace the password, and replace `neondb` and `public`
if your database or schema has a different name:

```sql
CREATE ROLE schemadrill_reader WITH LOGIN PASSWORD 'CHANGE_ME_STRONG_PASSWORD'
  NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE neondb TO schemadrill_reader;
GRANT USAGE ON SCHEMA public TO schemadrill_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO schemadrill_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO schemadrill_reader;
```

Repeat the last three statements for each additional schema. `ALTER DEFAULT PRIVILEGES` gives
the role access to tables that the role running it creates later.

Create the role with SQL. A role created in the Neon console may receive broader privileges and
be rejected.

## Step 2: Copy the connection string

1. Sign in to [neon.com](https://neon.com). No account yet? Create a free one, then come back.
2. Open your **Project** and pick the **branch** and **database** you want to query.
3. Click **Connect** on the project dashboard.
4. Copy the connection string, and use the read-only role's name and password in it. Both the
   direct and pooled strings are accepted.

The string must:

- use `postgresql://` or `postgres://`;
- point to a hostname ending in `.neon.tech`, on port 5432;
- have no URL options other than `sslmode` (`require` or `verify-full`) and `channel_binding`.

SchemaDrill always connects with `sslmode=verify-full`, even if the string says `require`.

## Step 3: Connect it in SchemaDrill

1. Open **Neon Database Connections**, paste the string and click **Inspect schemas**.
2. Select the schemas to include and click **Connect & Ingest**. This reads your table definitions
   and creates one embedding per table while you wait, for up to a minute. Views are not included,
   so the table count can be lower than the one shown when inspecting.
3. Your database appears in the dataset picker.

SchemaDrill checks the role when you inspect, connect or re-ingest. It looks for superuser,
`CREATEDB` and `CREATEROLE`, membership in certain write roles, table ownership, and `INSERT`,
`UPDATE`, `DELETE` or `TRUNCATE` privileges. The check does not cover every possible privilege
(for example, column-level grants or functions), and it is not repeated on each query. Queries
also run inside a `READ ONLY` transaction.

If you ask for a change to data or schema, SchemaDrill returns a script for you to review. It
does not run it.

## Limits

| Limit | Default |
| --- | --- |
| Connections per user | 3, including failed ones. Disconnect a failed one to free its place |
| Tables per connection | 200. Above this, connecting fails with a general error |
| Time to read the schemas | 60 seconds |
| Connect, re-ingest and disconnect requests | 10 per minute |
| Queries at once | 2 |
| Rows per result | 1000 |
| Result size / single value | 1 MiB / 64 KiB |
| Query time | 15 seconds |

Schema names must use only letters, digits and underscores to be queried, and can't start with a
digit. Table definitions include foreign keys between tables your role can read, which helps the model
join tables. If you connected before foreign keys were supported, **Re-ingest** the connection.

## How long the connection is kept

- A connection record expires **24 hours** after you connect or re-ingest it. Re-ingesting
  **before** it expires starts a new 24 hours.
- **After it expires, connect the database again as a new connection.** The app may still offer
  **Re-ingest** or **Reconnect & Re-ingest**, but for an expired connection this currently removes
  the record and shows "Connection not found".
- Expired records and their table definitions are deleted the next time SchemaDrill runs its
  cleanup (at server start, or when connections are listed, added or re-ingested). Deletion may
  happen some time after the 24 hours.
- **Disconnect** deletes the connection record, its table definitions and embeddings, and
  removes the string from the current browser tab.
- A connection stops working if you reset the role password, delete the role, project, branch
  or database, or Neon suspends the project. Paste a current string to reconnect.
- If you change your tables, **Re-ingest** the connection. Changes aren't detected automatically.
- If a re-ingest fails, you can't query the connection until one succeeds.
- Neon free-tier databases sleep when idle. The first query may take a few seconds while the
  database wakes up, and it uses your compute hours.

## If you don't have a Neon account

Sign up at [neon.com](https://neon.com), create a project, then return to SchemaDrill and follow
Step 1. SchemaDrill can't redirect you back automatically, because that needs Neon OAuth. See
[why-no-neon-oauth.md](../why-no-neon-oauth.md).

## Rotate or revoke access

To change the password:

```sql
ALTER ROLE schemadrill_reader PASSWORD 'new-password';
```

To remove the role, first remove its privileges, including the default privileges. Run this
for each schema you granted:

```sql
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE SELECT ON TABLES FROM schemadrill_reader;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM schemadrill_reader;
REVOKE USAGE ON SCHEMA public FROM schemadrill_reader;
```

Then drop it:

```sql
REVOKE CONNECT ON DATABASE neondb FROM schemadrill_reader;
DROP ROLE schemadrill_reader;
```

After either change, the old string can no longer open new connections.
