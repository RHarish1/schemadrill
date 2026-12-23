/** What to tell the user about a connection that isn't ready. `job` may belong to another one. */
export function ingestMessage(connection, job) {
  if (connection.ingest_status === "failed") {
    return "We couldn't prepare this schema. Re-ingest it to try again.";
  }
  if (connection.ingest_status !== "running") return null;
  if (!job || job.id !== connection.job_id) return "Preparing your schema.";
  if (job.attempt > 1) {
    return `This is taking longer than usual. Trying again (attempt ${job.attempt} of ${job.max_attempts}).`;
  }
  return `Preparing your schema: ${job.tables_done} of ${job.tables_total} tables.`;
}
