export type SelectOption = {
  value: string;
  label: string;
  group?: string;
  color?: string;
  hint?: string;
};

/** Rendering, keyboard focus and selection must share exactly one order. */
export function selectModel(options: SelectOption[]) {
  const buckets = new Map<string, SelectOption[]>();
  for (const option of options) {
    const group = option.group ?? "";
    const bucket = buckets.get(group);
    if (bucket) bucket.push(option);
    else buckets.set(group, [option]);
  }
  const groups = [...buckets.entries()];
  return { groups, options: groups.flatMap(([, entries]) => entries) };
}
