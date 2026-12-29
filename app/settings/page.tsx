"use client";

import { AppShell } from "@/components/app-shell";
import { ProfileSettings } from "@/components/profile-settings";
import { SettingsManager } from "@/components/settings-manager";

const SETTINGS_SECTIONS = [
  ["profile", "Appearance"],
  ["security-devices", "Security & devices"],
  ["household-people", "Household & people"],
  ["bank-connections", "Bank connections"],
  ["ai-assistant", "AI assistant"],
  ["data-backups", "Data & backups"],
  ["diagnostics", "Diagnostics"],
];

export default function SettingsPage() {
  return (
    <AppShell active="Settings">
      <div className="page-heading">
        <div>
          <p className="eyebrow">Household controls</p>
          <h1>Settings</h1>
          <p className="subtle">
            Manage independent users, connections, sessions, and data retention.
          </p>
        </div>
      </div>

      <nav className="settings-jumps" aria-label="Settings sections">
        {SETTINGS_SECTIONS.map(([id, label]) => (
          <a className="ghost-button" href={`#${id}`} key={id}>{label}</a>
        ))}
      </nav>
      <ProfileSettings />
      <SettingsManager />
    </AppShell>
  );
}
