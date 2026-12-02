
"use client";

import { Suspense } from "react";
import { useRouter, useSearchParams } from "next/navigation";

import Roadmap from "@/components/roadmap/Roadmap";
import SubjectTabs from "@/components/roadmap/SubjectTabs";
import ProtectedRoute from "@/components/ProtectedRoute";
import { useRoadmap } from "@/hooks/useRoadmap";

import type { RoadmapSubjectSummary } from "@/types/roadmap";

function normalizeSubjectName(name: string): string {
  return name.trim().toLowerCase();
}

function RoadmapPageContent() {
  const router = useRouter();
  const searchParams = useSearchParams();

  const subject = searchParams?.get("subject")?.trim() ?? null;

  const {
    roadmap,
    availableSubjects,
    activeSubject,
    isLoading,
    isFetching,
    isError,
    error,
    refetch,
  } = useRoadmap({ subject });

  // Derive the complete academic subject list from the roadmap.
  const academicSubjects =
    roadmap?.scope_data?.semesters?.flatMap(
      (semester) => semester.subjects ?? []
    ) ?? [];

  // Keep academic subjects even when they have zero missions.
  // Use backend summaries for actual mission statistics.
  const subjectMap = new Map<string, RoadmapSubjectSummary>();

  for (const academicSubject of academicSubjects) {
    const name = academicSubject.name?.trim();

    if (!name) continue;

    const key = normalizeSubjectName(name);

    if (!subjectMap.has(key)) {
      subjectMap.set(key, {
        name,
        total_missions: 0,
        completed_missions: 0,
        in_progress_missions: 0,
        progress_percentage: 0,
      });
    }
  }

  for (const summary of availableSubjects ?? []) {
    const name = summary.name?.trim();

    if (!name) continue;

    const key = normalizeSubjectName(name);
    const existing = subjectMap.get(key);

    subjectMap.set(key, {
      name: existing?.name ?? name,
      total_missions: summary.total_missions ?? 0,
      completed_missions: summary.completed_missions ?? 0,
      in_progress_missions: summary.in_progress_missions ?? 0,
      progress_percentage: summary.progress_percentage ?? 0,
    });
  }

  const subjects = Array.from(subjectMap.values()).sort((a, b) =>
    a.name.localeCompare(b.name)
  );

  return (
    <main className="min-h-screen px-6 py-8">
      <div className="mx-auto max-w-6xl">
        <header className="rise mb-7">
          <p className="text-sm text-[var(--text-secondary)]">
            Your learning journey
          </p>

          <h1 className="mt-1 text-2xl font-bold tracking-tight text-[var(--text-primary)] sm:text-3xl">
            Your Roadmap
          </h1>
        </header>

        {!isLoading && subjects.length > 0 && (
          <SubjectTabs
            subjects={subjects}
            selectedSubject={subject}
            activeSubject={activeSubject}
          />
        )}

        {isLoading ? (
          <div className="flex min-h-[45vh] items-center justify-center">
            <div className="flex flex-col items-center text-center">
              <div className="relative flex h-14 w-14 items-center justify-center">
                <div className="absolute inset-0 rounded-full border-[3px] border-[var(--border)]" />
                <div className="absolute inset-0 animate-spin rounded-full border-[3px] border-transparent border-t-[var(--primary)]" />
                <div className="h-2.5 w-2.5 rounded-full bg-[var(--primary)]" />
              </div>

              <h2 className="mt-6 text-base font-semibold text-[var(--text-primary)]">
                Preparing your roadmap
              </h2>

              <p className="mt-2 max-w-xs text-sm leading-6 text-[var(--text-secondary)]">
                Loading your learning journey. This will only take a moment.
              </p>
            </div>
          </div>
        ) : isError ? (
          <section className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-6">
            <h2 className="font-semibold text-[var(--text-primary)]">
              Unable to load your roadmap.
            </h2>

            <p className="mt-2 text-sm text-[var(--text-secondary)]">
              {error instanceof Error
                ? error.message
                : "Something went wrong."}
            </p>

            <button
              type="button"
              onClick={() => refetch()}
              className="mt-4 rounded-lg bg-[var(--primary)] px-4 py-2 text-sm font-medium text-[var(--surface)] transition hover:opacity-90"
            >
              Try again
            </button>
          </section>
        ) : !roadmap ? (
          <section className="rounded-2xl border border-dashed border-[var(--border)] bg-[var(--surface)] p-8">
            <h2 className="text-lg font-semibold text-[var(--text-primary)]">
              {subject
                ? `No roadmap for ${subject}`
                : "Your roadmap is being prepared"}
            </h2>

            <p className="mt-2 max-w-lg text-sm leading-6 text-[var(--text-secondary)]">
              {subject
                ? "There are currently no missions available for this subject. Select another subject or view all subjects."
                : "Your roadmap will appear here once it has been generated."}
            </p>

            {isFetching && (
              <div className="mt-6 overflow-hidden rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 sm:p-6">
                <div className="flex items-center gap-4">
                  <div className="relative flex h-12 w-12 shrink-0 items-center justify-center rounded-xl bg-[var(--surface-muted)]">
                    <div className="absolute inset-0 animate-spin rounded-xl border-2 border-transparent border-t-[var(--primary)]" />
                    <svg
                      className="h-6 w-6 text-[var(--primary)]"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="1.7"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      aria-hidden="true"
                    >
                      <path d="M3 17.5 8.5 12l4 3.5L21 6" />
                      <path d="M15 6h6v6" />
                    </svg>
                  </div>

                  <div className="min-w-0 flex-1">
                    <h3 className="text-base font-semibold text-[var(--text-primary)]">
                      Checking your roadmap
                    </h3>
                    <p className="mt-1 text-sm leading-6 text-[var(--text-secondary)]">
                      Fetching the latest learning missions and updating your
                      learning journey.
                    </p>
                  </div>
                </div>

                <div className="mt-5 h-1.5 overflow-hidden rounded-full bg-[var(--surface-muted)]">
                  <div className="h-full w-1/3 animate-pulse rounded-full bg-[var(--primary)]" />
                </div>

                <div className="mt-4 flex items-center gap-2 text-xs font-medium text-[var(--text-secondary)]">
                  <svg
                    className="h-4 w-4 text-[var(--primary)]"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="1.8"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="m12 3 1.9 5.8L20 11l-6.1 2.2L12 19l-2-5.8L4 11l6-2.2L12 3Z" />
                  </svg>
                  Getting your learning journey ready...
                </div>
              </div>
            )}

            {subject && (
              <button
                type="button"
                onClick={() => router.push("/roadmap")}
                className="mt-5 rounded-xl bg-[var(--primary)] px-4 py-2.5 text-sm font-medium text-[var(--surface)] transition hover:opacity-90"
              >
                View all subjects
              </button>
            )}
          </section>
        ) : (
          <Roadmap
            roadmap={roadmap}
            onMissionClick={(mission) => {
              router.push(`/missions/${mission.id}`);
            }}
          />
        )}
      </div>
    </main>
  );
}

export default function RoadmapPage() {
  return (
    <ProtectedRoute>
      <Suspense
        fallback={
          <main className="flex min-h-[70vh] items-center justify-center px-6">
            <p className="text-sm text-[var(--text-secondary)]">
              Loading roadmap...
            </p>
          </main>
        }
      >
        <RoadmapPageContent />
      </Suspense>
    </ProtectedRoute>
  );
}
