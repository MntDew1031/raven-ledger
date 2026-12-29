"use client";

import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import Link from "next/link";
import {
  ListChecks,
  Repeat,
  Workflow,
} from "lucide-react";
import { AppShell } from "@/components/app-shell";
import { OrganizerReview } from "@/components/organizer-review";
import { RecurringManager } from "@/components/recurring-manager";
import { RulesManager } from "@/components/rules-manager";

const SECTIONS = [
  { id: "suggestions", label: "Suggestions", icon: ListChecks, detail: "Review category and budget changes Raven proposes before applying them.", Content: OrganizerReview },
  { id: "rules", label: "Rules", icon: Workflow, detail: "Set up rules to categorize matching transactions automatically.", Content: RulesManager },
  { id: "bills", label: "Bills & subscriptions", icon: Repeat, detail: "Review recurring payments and check when the next one is expected.", Content: RecurringManager },
];

function AutomationSections() {
  const selected = useSearchParams().get("section");
  const section = SECTIONS.find(({ id }) => id === selected) ?? SECTIONS[0];
  const { Content } = section;

  return (
    <>
      <nav className="automation-tabs" aria-label="Automation">
        {SECTIONS.map(({ id, label, icon: Icon }) => (
          <Link
            aria-current={section.id === id ? "page" : undefined}
            className="ghost-button"
            href={id === "suggestions" ? "/automation" : `/automation?section=${id}`}
            key={id}
            scroll={false}
          >
            <Icon size={14} aria-hidden="true" /> {label}
          </Link>
        ))}
      </nav>
      <p className="subtle automation-intro">{section.detail}</p>
      <Content />
    </>
  );
}

export default function AutomationPage() {
  return (
    <AppShell active="Automation">
      <Suspense>
        <AutomationSections />
      </Suspense>
    </AppShell>
  );
}
