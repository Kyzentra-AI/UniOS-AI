-- Migration 009: Add error_message column to syllabus_documents for actionable failure reporting
ALTER TABLE public.syllabus_documents
    ADD COLUMN IF NOT EXISTS error_message TEXT NULL;

