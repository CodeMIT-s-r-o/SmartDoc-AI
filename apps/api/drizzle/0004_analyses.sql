CREATE TABLE "analyses" (
	"id" uuid PRIMARY KEY DEFAULT gen_random_uuid() NOT NULL,
	"tenant_id" uuid NOT NULL,
	"kind" text NOT NULL,
	"document_id" uuid NOT NULL,
	"other_document_id" uuid,
	"input_hash" text NOT NULL,
	"status" text DEFAULT 'queued' NOT NULL,
	"attempts" integer DEFAULT 0 NOT NULL,
	"max_attempts" integer DEFAULT 3 NOT NULL,
	"run_after" timestamp with time zone DEFAULT now() NOT NULL,
	"locked_at" timestamp with time zone,
	"locked_by" text,
	"lease_token" uuid,
	"error_code" text,
	"last_error" text,
	"result" jsonb,
	"cost_usd" numeric(14, 10),
	"created_at" timestamp with time zone DEFAULT now() NOT NULL,
	"updated_at" timestamp with time zone DEFAULT now() NOT NULL,
	"finished_at" timestamp with time zone,
	CONSTRAINT "analyses_kind_check" CHECK (kind IN ('summary', 'compare')),
	CONSTRAINT "analyses_status_check" CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
	CONSTRAINT "analyses_documents_check" CHECK (CASE kind WHEN 'compare' THEN other_document_id IS NOT NULL AND other_document_id <> document_id
        ELSE other_document_id IS NULL END),
	CONSTRAINT "analyses_result_check" CHECK ((status = 'succeeded') = (result IS NOT NULL))
);
--> statement-breakpoint
ALTER TABLE "llm_calls" DROP CONSTRAINT "llm_calls_purpose_check";--> statement-breakpoint
ALTER TABLE "analyses" ADD CONSTRAINT "analyses_tenant_id_users_id_fk" FOREIGN KEY ("tenant_id") REFERENCES "public"."users"("id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
ALTER TABLE "analyses" ADD CONSTRAINT "analyses_document_id_documents_id_fk" FOREIGN KEY ("document_id") REFERENCES "public"."documents"("id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
ALTER TABLE "analyses" ADD CONSTRAINT "analyses_other_document_id_documents_id_fk" FOREIGN KEY ("other_document_id") REFERENCES "public"."documents"("id") ON DELETE cascade ON UPDATE no action;--> statement-breakpoint
CREATE UNIQUE INDEX "analyses_tenant_input_uq" ON "analyses" USING btree ("tenant_id","kind","input_hash") WHERE status <> 'failed';--> statement-breakpoint
CREATE INDEX "analyses_queued_run_after_idx" ON "analyses" USING btree ("run_after") WHERE status = 'queued';--> statement-breakpoint
CREATE INDEX "analyses_document_idx" ON "analyses" USING btree ("document_id");--> statement-breakpoint
CREATE INDEX "analyses_other_document_idx" ON "analyses" USING btree ("other_document_id");--> statement-breakpoint
-- Hand-edited: NOT VALID skips the scan of the whole ledger. The migrator runs every pending
-- migration in one transaction and DROP CONSTRAINT holds an ACCESS EXCLUSIVE lock until it
-- commits, so a scan here (or a VALIDATE in the same transaction) would block ledger writes for its
-- whole length. Existing rows pass by construction: the new list contains every old purpose. New
-- and updated rows are checked as usual.
ALTER TABLE "llm_calls" ADD CONSTRAINT "llm_calls_purpose_check" CHECK (purpose IN ('chat', 'rewrite', 'query_embed', 'doc_embed', 'judge', 'eval', 'summary', 'compare', 'agent')) NOT VALID;--> statement-breakpoint
-- Hand-written: both services update the row, so the timestamp is maintained by the database.
CREATE TRIGGER "analyses_set_updated_at" BEFORE UPDATE ON "analyses"
  FOR EACH ROW EXECUTE FUNCTION "set_updated_at"();
