/** The residual is distinct from a household's actual Savings spending group. */
export function cashFlowNodeLabel(node: { kind: string; name: string }): string {
  return node.kind === "savings" ? "Net savings" : node.name;
}
