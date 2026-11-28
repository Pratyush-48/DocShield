"use client";

export function AiToggle({ checked, disabled, onChange }) {
  return (
    <label className="flex w-full max-w-xl cursor-pointer items-start gap-3 rounded-xl border border-border bg-surface px-4 py-3 text-left">
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="mt-1 accent-accent"
      />
      <span className="space-y-1">
        <span className="block text-sm">AI detection</span>
        <span className="block text-xs text-muted">
          Finds names, addresses and handwriting that patterns miss. The document is sent to an external AI provider.
          Off by default.
        </span>
      </span>
    </label>
  );
}
