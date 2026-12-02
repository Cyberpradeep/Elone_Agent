// Tabs built by Track A (A10). The console shell reserves their place so they slot in without layout changes.
export function TrackAPanel({ name }: { name: string }) {
  return (
    <section className="track-a" aria-label={name}>
      <h3>{name}</h3>
      <p className="muted">
        This tab is built by Track A (Execution plan, approval window, Autonomy and Report screens). It plugs into this
        shell when ready.
      </p>
    </section>
  );
}
