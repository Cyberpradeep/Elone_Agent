import { tone } from "../format";

export function Badge({ value, label }: { value: string | null | undefined; label?: string }) {
  return <span className={`badge badge-${tone(value)}`}>{label ?? value ?? "—"}</span>;
}
